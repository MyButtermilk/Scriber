"use client";

import "@/styles/dictation-overlay.css";

import { useCallback, useEffect, useRef, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import { isTauriRuntime, loadBackendBaseUrlFromTauri, setTrayRecordingState } from "@/lib/backend";
import { requestLiveMicStop } from "@/lib/live-mic-control";
import { createLiveMicSessionMessageGate } from "@/lib/runtime-message-state";
import { createNativeOverlayStateGate } from "@/lib/native-overlay-state";
import { createOverlayMeter } from "@/lib/native-overlay-visualizer";
import { RecordingVisualizer } from "./RecordingVisualizer";
import { overlayBackground, PILL_HEIGHT, PILL_WIDTH } from "@/lib/overlay-palette";
import type { OverlayVisualizerStyle } from "@/lib/api-types";
import {
  DEFAULT_OVERLAY_VISUALIZER_STYLE,
  DEFAULT_VISUALIZER_BAR_COUNT,
  loadVisualizerSettings,
  isOverlayVisualizerStyle,
  normalizeOverlayVisualizerStyle,
} from "@/lib/visualizer-settings";
import { useBackendSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { useI18n } from "@/i18n";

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

const PILL_RADIUS = PILL_HEIGHT / 2;
const OVERLAY_DROP_SHADOW = "0 7px 15px -6px rgba(7, 19, 31, 0.42), 0 15px 28px -15px rgba(7, 19, 31, 0.30)";
const NATIVE_RMS_FALLBACK_AFTER_MS = 250;

const ERROR_PILL_BACKGROUND = "linear-gradient(90deg, #2a0a0e 0%, #3b0d14 50%, #26080c 100%)";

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
  return isOverlayVisualizerStyle(value) ? value : null;
}

function devOverlayStyleFromLocation(): OverlayVisualizerStyle {
  return devOverlayStyleOverrideFromLocation() ?? DEFAULT_OVERLAY_VISUALIZER_STYLE;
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
    >
      <span className="native-stop-icon" aria-hidden="true" />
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
  const [meter] = useState(() => createOverlayMeter(devOverlayRmsFromLocation()));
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
          meter.setRms(msg.rms);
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
          meter.setRms(0);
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
    [acceptSessionMessage, meter, refreshVisualizerSettings],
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
        meter.setRms(event.payload.rms);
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
            meter.setRms(snapshot.lastRms);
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
  }, [meter]);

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
            data-mode={mode}
            style={{
              zIndex: 1,
              borderRadius: PILL_RADIUS,
              overflow: "hidden",
              width: PILL_WIDTH,
              height: PILL_HEIGHT,
              background: mode === "error" ? ERROR_PILL_BACKGROUND : overlayBackground[overlayVisualizerStyle],
            }}
          >
            {mode === "recording" ? (
              <>
                <RecordingVisualizer
                  active
                  meter={meter}
                  style={overlayVisualizerStyle}
                  barCount={visualizerBarCount}
                />
                <RecordingStop />
              </>
            ) : (
              <div role="status" className="native-recording-status">
                {mode === "error" ? (
                  <span className="native-dictation-alert" data-testid="native-recording-error" aria-hidden="true">
                    !
                  </span>
                ) : (
                  <span className="native-dictation-progress" aria-hidden="true" />
                )}
                <span className="truncate">
                  {mode === "error"
                    ? overlayErrorLabel(errorCategory, t)
                    : mode === "initializing"
                      ? t("Preparing…")
                      : t("Transcribing…")}
                </span>
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
