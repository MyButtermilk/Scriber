"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { AlertCircle, Square } from "lucide-react";
import { listen } from "@tauri-apps/api/event";
import { isTauriRuntime, loadBackendBaseUrlFromTauri, setTrayRecordingState } from "@/lib/backend";
import { requestLiveMicStop } from "@/lib/live-mic-control";
import { createLiveMicSessionMessageGate } from "@/lib/runtime-message-state";
import { createNativeOverlayStateGate } from "@/lib/native-overlay-state";
import { RecordingVisualizer } from "./RecordingVisualizer";
import { overlayBackground, PILL_HEIGHT, PILL_WIDTH } from "@/lib/overlay-palette";
import type { OverlayVisualizerStyle } from "@/lib/api-types";
import {
  DEFAULT_OVERLAY_VISUALIZER_STYLE,
  DEFAULT_VISUALIZER_BAR_COUNT,
  loadVisualizerSettings,
  normalizeOverlayVisualizerStyle,
} from "@/lib/visualizer-settings";
import { useBackendSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { useI18n } from "@/i18n";
import { TranscriptionShimmerText } from "@/components/ui/transcription-shimmer-text";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";

type OverlayMode = "hidden" | "initializing" | "recording" | "transcribing" | "error";

type OverlayEventPayload = {
  revision?: number;
  apiVersion?: string;
  renderer?: string;
  mode?: string;
  errorCategory?: string | null;
  visible?: boolean;
  rms?: number;
  lastRms?: number;
};

const PILL_PADDING = 5;
const STOP_BUTTON_SIZE = PILL_HEIGHT - PILL_PADDING * 2;
const STOP_ICON_SIZE = 12;
const OVERLAY_CONTENT_WIDTH = PILL_WIDTH - PILL_PADDING * 2;
const PILL_RADIUS = PILL_HEIGHT / 2;
const OVERLAY_DROP_SHADOW = "0 7px 15px -6px rgba(7, 19, 31, 0.42), 0 15px 28px -15px rgba(7, 19, 31, 0.30)";
const OVERLAY_INSET_SHADOW = "inset 0 0 0 1px rgba(255, 255, 255, 0.10)";
const NATIVE_RMS_FALLBACK_AFTER_MS = 250;

const ERROR_PILL_BACKGROUND = "linear-gradient(90deg, #2a0a0e 0%, #3b0d14 50%, #26080c 100%)";
const ERROR_INSET_SHADOW = "inset 0 0 0 1px rgba(248, 113, 113, 0.35)";

function normalizeMode(value: unknown): OverlayMode {
  const mode = String(value || "")
    .trim()
    .toLowerCase();
  if (mode === "initializing" || mode === "recording" || mode === "transcribing" || mode === "error") {
    return mode;
  }
  return "hidden";
}

function overlayErrorLabel(category: string | null | undefined, t: ReturnType<typeof useI18n>["t"]): string {
  switch (
    String(category || "")
      .trim()
      .toLowerCase()
  ) {
    case "transient_network":
      return t("No connection");
    case "transient_provider":
      return t("Service unavailable");
    case "auth_invalid":
      return t("Check API key");
    case "auth_expired":
      return t("Check plan or credits");
    case "provider_limit":
      return t("Limit reached");
    case "device_unavailable":
      return t("Check microphone");
    case "device_permission":
      return t("Mic access blocked");
    case "audio_invalid":
      return t("Check audio");
    case "config_invalid":
      return t("Check settings");
    default:
      return t("Dictation failed");
  }
}

function modeFromNativeOverlayState(payload: OverlayEventPayload | null | undefined): OverlayMode {
  if (!payload || payload.visible === false) return "hidden";
  return normalizeMode(payload.mode);
}

function devOverlayModeFromLocation(): OverlayMode {
  if (typeof window === "undefined") return "hidden";
  const params = new URLSearchParams(window.location.search);
  return normalizeMode(params.get("overlayMode"));
}

function devOverlayRmsFromLocation(): number {
  if (typeof window === "undefined") return 0;
  const params = new URLSearchParams(window.location.search);
  const fallback = isTauriRuntime() ? 0 : 0.32;
  const configured = params.get("overlayRms");
  const rms = configured === null ? fallback : Number(configured);
  return Math.min(1, Math.max(0, Number.isFinite(rms) ? rms : fallback));
}

function devOverlayStyleOverrideFromLocation(): OverlayVisualizerStyle | null {
  if (typeof window === "undefined") return null;
  const value = new URLSearchParams(window.location.search).get("overlayStyle");
  return value === "bars" || value === "energy_wave" || value === "blue_flame" ? value : null;
}

function devOverlayStyleFromLocation(): OverlayVisualizerStyle {
  return devOverlayStyleOverrideFromLocation() ?? DEFAULT_OVERLAY_VISUALIZER_STYLE;
}

function StatusContent({
  mode,
  visualizerStyle,
}: {
  mode: "initializing" | "transcribing";
  visualizerStyle: OverlayVisualizerStyle;
}) {
  const { t } = useI18n();
  const label = mode === "initializing" ? t("Preparing...") : t("Transcribing...");

  if (mode === "transcribing") {
    return (
      <div className="flex h-full w-full items-center justify-center">
        <TranscriptionShimmerText
          tone={visualizerStyle === "energy_wave" ? "energy" : visualizerStyle === "bars" ? "mint" : "blue"}
          className="text-[12px] font-medium leading-none"
        >
          {label}
        </TranscriptionShimmerText>
      </div>
    );
  }

  return (
    <div className="flex h-full w-full items-center justify-center gap-1.5 text-[#e7fbf5]">
      <WavePhysicsLoader size="inline" theme="dark" />
      <span className="text-[12px] font-medium leading-none">{label}</span>
    </div>
  );
}

function RecordingStop() {
  const { t } = useI18n();
  const [state, setState] = useState<"idle" | "sending" | "sent" | "retry">("idle");
  const pending = useRef(false);

  useEffect(() => {
    if (state !== "sent") return;
    // The native transition normally unmounts this control immediately. If
    // acknowledgement is lost, offer a retry without issuing another request.
    const timer = setTimeout(() => {
      pending.current = false;
      setState("retry");
    }, 4000);
    return () => clearTimeout(timer);
  }, [state]);

  async function stop() {
    if (pending.current) return;
    pending.current = true;
    setState("sending");
    try {
      await requestLiveMicStop();
      setState("sent");
    } catch {
      pending.current = false;
      setState("retry");
    }
  }

  const busy = state === "sending" || state === "sent";
  const label = state === "retry" ? t("Try stopping again") : busy ? t("Stopping…") : t("Stop recording");
  return (
    <button
      data-testid="native-recording-stop"
      data-feedback={state !== "idle"}
      type="button"
      aria-label={label}
      aria-disabled={busy}
      onClick={stop}
      className="native-recording-stop"
      style={{ height: STOP_BUTTON_SIZE }}
    >
      <span className="native-stop-icon" style={{ width: STOP_BUTTON_SIZE }}>
        <Square size={STOP_ICON_SIZE} fill="currentColor" aria-hidden="true" />
      </span>
      {state !== "idle" && <span role="status">{label}</span>}
    </button>
  );
}

export default function NativeRecordingOverlay() {
  const { t } = useI18n();
  const [backendReady, setBackendReady] = useState(!isTauriRuntime());
  const [mode, setMode] = useState<OverlayMode>(() => devOverlayModeFromLocation());
  const [errorCategory, setErrorCategory] = useState<string | null>(null);
  const [visualizerBarCount, setVisualizerBarCount] = useState(DEFAULT_VISUALIZER_BAR_COUNT);
  const [overlayVisualizerStyle, setOverlayVisualizerStyle] = useState<OverlayVisualizerStyle>(() =>
    devOverlayStyleFromLocation(),
  );
  const rmsRef = useRef(devOverlayRmsFromLocation());
  const [acceptSessionMessage] = useState(createLiveMicSessionMessageGate);
  const lastWsRmsAtRef = useRef(Number.NEGATIVE_INFINITY);
  const visualizerSettingsRequestRef = useRef<AbortController | null>(null);
  const settingsLoaded = useRef(false);
  const isDevOverlayPreview = !isTauriRuntime() && devOverlayModeFromLocation() !== "hidden";
  const visible = mode !== "hidden";

  const refreshVisualizerSettings = useCallback(async () => {
    visualizerSettingsRequestRef.current?.abort();
    const controller = new AbortController();
    visualizerSettingsRequestRef.current = controller;
    try {
      const settings = await loadVisualizerSettings(controller.signal);
      if (controller.signal.aborted) return;
      settingsLoaded.current = true;
      setVisualizerBarCount(settings.barCount);
      const devOverride = isTauriRuntime() ? null : devOverlayStyleOverrideFromLocation();
      setOverlayVisualizerStyle(devOverride ?? normalizeOverlayVisualizerStyle(settings.overlayStyle));
    } catch (error) {
      if ((error as { name?: string })?.name === "AbortError") return;
      // Keep the last known-good renderer choice through transient reconnects.
    } finally {
      if (visualizerSettingsRequestRef.current === controller) {
        visualizerSettingsRequestRef.current = null;
      }
    }
  }, []);

  useEffect(() => {
    if (!backendReady || isDevOverlayPreview) return;
    void refreshVisualizerSettings();
    return () => visualizerSettingsRequestRef.current?.abort();
  }, [backendReady, isDevOverlayPreview, refreshVisualizerSettings]);

  const applyWsMessage = useCallback(
    (msg: ScriberWebSocketMessage) => {
      if (!acceptSessionMessage(msg)) return;

      switch (msg.type) {
        case "audio_level":
          rmsRef.current = Math.min(1, Math.max(0, Number(msg.rms) || 0));
          lastWsRmsAtRef.current = performance.now();
          break;
        case "state":
        case "status":
          if (msg.micStartPending) {
            setMode("initializing");
          } else if (msg.recordingState === "recording" || msg.listening) {
            setMode("recording");
          } else if (msg.recordingState === "initializing") {
            setMode("initializing");
          } else if (msg.recordingState === "finalizing" || msg.transcribing) {
            setMode("transcribing");
          }
          break;
        case "session_started":
          rmsRef.current = 0;
          setMode("initializing");
          break;
        case "transcribing":
          setMode("transcribing");
          break;
        case "session_finished":
        case "error":
          // In the desktop runtime, only the native overlay event may hide the
          // renderer. A terminal WebSocket message does not prove that the
          // always-on-top native window has completed its physical hide.
          if (!isTauriRuntime()) {
            setMode("hidden");
          }
          break;
        case "settings_updated":
          void refreshVisualizerSettings();
          break;
      }
    },
    [acceptSessionMessage, refreshVisualizerSettings],
  );

  useEffect(() => {
    document.documentElement.dataset.scriberOverlayWindow = "true";
    document.body.dataset.scriberOverlayWindow = "true";
    return () => {
      delete document.documentElement.dataset.scriberOverlayWindow;
      delete document.body.dataset.scriberOverlayWindow;
    };
  }, []);

  useEffect(() => {
    let cancelled = false;
    void loadBackendBaseUrlFromTauri().finally(() => {
      if (!cancelled) {
        setBackendReady(true);
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (!isTauriRuntime()) return;
    let unlisten: (() => void) | undefined;
    let disposed = false;
    const acceptNativeState = createNativeOverlayStateGate();
    void listen<OverlayEventPayload>("scriber-overlay-state", (event) => {
      if (disposed || !acceptNativeState(event.payload)) return;
      const wsRmsIsStale = performance.now() - lastWsRmsAtRef.current >= NATIVE_RMS_FALLBACK_AFTER_MS;
      if (wsRmsIsStale && Number.isFinite(event.payload.rms)) {
        rmsRef.current = Math.min(1, Math.max(0, Number(event.payload.rms)));
      }
      const nextMode = modeFromNativeOverlayState(event.payload);
      setMode((currentMode) => (currentMode === nextMode ? currentMode : nextMode));
      setErrorCategory(nextMode === "error" ? (event.payload.errorCategory ?? null) : null);
    })
      .then(async (cleanup) => {
        if (disposed) {
          cleanup();
          return;
        }

        // Register the event listener first, then reconcile the authoritative native snapshot.
        // The WebView is pre-created while hidden, so the first hotkey event may otherwise arrive
        // while this lazy-loaded component is still mounting and leave a transparent window.
        unlisten = cleanup;
        try {
          const { invoke } = await import("@tauri-apps/api/core");
          const snapshot = await invoke<OverlayEventPayload>("native_overlay_renderer_ready");
          if (disposed || !acceptNativeState(snapshot)) return;
          if (Number.isFinite(snapshot.lastRms)) {
            rmsRef.current = Math.min(1, Math.max(0, Number(snapshot.lastRms)));
          }
          const nextSnapshotMode = modeFromNativeOverlayState(snapshot);
          setMode(nextSnapshotMode);
          setErrorCategory(nextSnapshotMode === "error" ? (snapshot.errorCategory ?? null) : null);
        } catch (error) {
          console.debug("Native overlay renderer handshake failed.", error);
        }
      })
      .catch((error) => console.debug("Native overlay event listener failed.", error));
    return () => {
      disposed = true;
      unlisten?.();
    };
  }, []);

  useEffect(() => {
    if (!isTauriRuntime()) return;
    const active = mode === "initializing" || mode === "recording";
    const trayMode = visible && mode !== "error" ? mode : "idle";
    void setTrayRecordingState(active, trayMode).catch((error) => {
      console.debug("Native overlay tray state sync failed.", error);
    });
  }, [mode, visible]);

  useBackendSocket({
    enabled: backendReady && !isDevOverlayPreview,
    reconnectDelay: 750,
    maxReconnectDelay: 750,
    onMessage: applyWsMessage,
    onOpen(reconnected) {
      if (reconnected || (!settingsLoaded.current && !visualizerSettingsRequestRef.current)) {
        void refreshVisualizerSettings();
      }
    },
  });

  return (
    <div className="flex h-screen w-screen items-center justify-center bg-transparent">
      {visible && (
        <div className="relative inline-flex" style={{ isolation: "isolate" }}>
          <div
            aria-hidden="true"
            className="native-recording-pill-shadow absolute inset-0"
            style={{
              zIndex: 0,
              borderRadius: PILL_RADIUS,
              background: "rgba(7, 19, 31, 0.18)",
              boxShadow: OVERLAY_DROP_SHADOW,
              transform: "translateY(5px) scaleX(0.96) scaleY(0.86)",
              pointerEvents: "none",
            }}
          />
          <div
            data-testid="native-recording-pill"
            data-visualizer-style={overlayVisualizerStyle}
            className="native-recording-pill relative flex items-center"
            style={{
              zIndex: 1,
              borderRadius: PILL_RADIUS,
              padding: PILL_PADDING,
              overflow: "hidden",
              boxShadow: mode === "error" ? ERROR_INSET_SHADOW : OVERLAY_INSET_SHADOW,
              width: PILL_WIDTH,
              height: PILL_HEIGHT,
              background: mode === "error" ? ERROR_PILL_BACKGROUND : overlayBackground[overlayVisualizerStyle],
            }}
          >
            {mode === "recording" && (
              <RecordingVisualizer
                active
                rmsRef={rmsRef}
                style={overlayVisualizerStyle}
                barCount={visualizerBarCount}
              />
            )}
            <div
              className="relative z-10 flex items-center"
              style={{ width: OVERLAY_CONTENT_WIDTH, height: STOP_BUTTON_SIZE }}
            >
              {mode === "recording" ? (
                <RecordingStop />
              ) : mode === "error" ? (
                <div
                  data-testid="native-recording-error"
                  role="status"
                  className="flex w-full items-center justify-center gap-1.5 px-2.5 text-red-100"
                >
                  <AlertCircle size={14} className="shrink-0 text-red-400" aria-hidden="true" />
                  <span className="truncate text-[12px] font-medium leading-none">
                    {overlayErrorLabel(errorCategory, t)}
                  </span>
                </div>
              ) : (
                <div role="status" className="h-full w-full">
                  <StatusContent mode={mode} visualizerStyle={overlayVisualizerStyle} />
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
