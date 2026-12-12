import { useEffect, useState, useCallback, memo, useMemo, useRef, type RefObject } from "react";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { Clock, Globe, Mic } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  TranscriptHistoryActions,
  TranscriptHistoryCard,
  TranscriptHistoryDate,
} from "@/components/transcript-history-card";
import { useTranscriptHistoryActions, type TranscriptHistoryCardProps } from "@/hooks/use-transcript-history-actions";
import { PageIntro } from "@/components/page-intro";
import { TranscriptionHistoryToolbar } from "@/components/transcription-history-toolbar";
import { TranscriptHistoryPanel } from "@/components/transcript-history-panel";
import { VirtualTranscriptHistory } from "@/components/virtual-transcript-history";
import { transcriptHistoryItemKey } from "@/lib/virtual-transcript-history-layout";
import { EmptyState } from "@/components/ui/empty-state";
import { WavePhysicsLoader } from "@/components/ui/wave-physics-loader";
import { useQueryClient } from "@tanstack/react-query";
import type { BackendStateResponse, TranscriptHistoryItem } from "@/lib/api-types";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { toast } from "@/hooks/use-toast";
import { showRecordingErrorToast } from "@/lib/recording-error-toast";
import { useTranscriptHistoryPanelState } from "@/hooks/use-transcript-history-panel-state";
import { formatDurationLikeYoutube } from "@/lib/duration";
import {
  DEFAULT_VISUALIZER_BAR_COUNT,
  loadVisualizerBarCount,
  normalizeVisualizerBarCount,
} from "@/lib/visualizer-settings";
import { useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import { transcriptHistoryPeriod } from "@/lib/transcript-history-period";
import {
  captureBenchmarkButtonActivationMarker,
  presentLiveMicControlFailure,
  requestLiveMicStart,
  requestLiveMicStop,
} from "@/lib/live-mic-control";
import { useBackendActions } from "@/hooks/use-backend-status";
import { createLiveMicSnapshotFence } from "@/lib/runtime-message-state";
import { useRecordingHotkey } from "@/hooks/use-recording-hotkey";
import { HotkeySentence } from "@/components/hotkey-keycaps";
import { hotkeyKeyLabels } from "@/lib/hotkey-labels";

import { overlayVisualizerLevelFromRms } from "@/lib/native-overlay-visualizer";

type LiveRecordingState = "idle" | "initializing" | "recording" | "finalizing" | "completed" | "failed";
type WebSocketStateMessage = Extract<ScriberWebSocketMessage, { type: "state" }>;
type BackendLiveStateSnapshot = BackendStateResponse | WebSocketStateMessage;

function coerceRecordingState(value: unknown, fallback: LiveRecordingState = "idle"): LiveRecordingState {
  switch (value) {
    case "idle":
    case "initializing":
    case "recording":
    case "finalizing":
    case "completed":
    case "failed":
      return value;
    default:
      return fallback;
  }
}

function localizedLiveStatus(
  value: string | null | undefined,
  fallback: string,
  t: ReturnType<typeof useI18n>["t"],
): string {
  const source = String(value || fallback).trim();
  if (source.startsWith("Error: ")) {
    return `${t("Error")}: ${source.slice("Error: ".length)}`;
  }
  return t(source);
}

function localizedTranscriptLanguage(value: string | null | undefined, t: ReturnType<typeof useI18n>["t"]): string {
  const source = String(value || "").trim();
  if (!source) return t("Unknown language");
  const baseCode = source.toLowerCase().split(/[-_]/, 1)[0];
  const labelByCode: Record<string, string> = {
    auto: "Auto-detect",
    de: "German",
    en: "English",
    es: "Spanish",
    fr: "French",
    it: "Italian",
  };
  return t(labelByCode[baseCode] || source);
}

// Memoized TranscriptCard to prevent unnecessary re-renders
const TranscriptCard = memo(function TranscriptCard(props: TranscriptHistoryCardProps) {
  const { item, viewMode } = props;
  const { t } = useI18n();
  const languageLabel = localizedTranscriptLanguage(item.language, t);
  const failed = item.status === "failed";
  const failedBadge = failed ? (
    <Badge variant="outline" className="border-red-200 bg-red-50 text-ui-micro text-red-600">
      {t("Failed")}
    </Badge>
  ) : null;
  const snippet = (item.preview || "").trim();
  const visibleSnippet =
    snippet && snippet !== item.title
      ? snippet
      : item.status === "processing" || item.status === "recording"
        ? t(item.step || "Transcription in progress")
        : item.title.trim() || t("No transcript preview available");

  return (
    <TranscriptHistoryCard
      {...props}
      className={`live-recording-card ${viewMode === "grid" ? "perf-scroll-grid p-[18px]" : "p-3.5 sm:p-4"} h-full rounded-[18px]`}
    >
      {viewMode === "list" ? (
        // List View
        <div className="flex min-h-[72px] flex-col gap-3 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
          <div className="flex min-w-0 flex-1 items-center gap-3.5">
            <div className="live-recording-icon flex h-10 w-10 shrink-0 items-center justify-center rounded-[11px]">
              <Mic className="h-[18px] w-[18px] stroke-[1.65px]" aria-hidden="true" />
            </div>
            <div className="min-w-0 flex-1">
              <h3>
                <button
                  type="button"
                  className="line-clamp-2 min-h-11 w-full rounded-sm text-left font-heading text-[14.5px] font-medium leading-[1.45] tracking-[-0.006em] text-foreground outline-none transition-colors duration-[var(--duration-quick)] group-hover:text-primary focus-visible:ring-2 focus-visible:ring-ring/60 motion-reduce:transition-none sm:min-h-0"
                >
                  {visibleSnippet}
                </button>
              </h3>
              <p className="mt-1.5 flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 text-[11px] text-muted-foreground">
                <TranscriptHistoryDate item={item} className="font-medium" />
                <span aria-hidden="true" className="text-foreground/20">
                  •
                </span>
                <span className="inline-flex items-center gap-1.5 tabular-nums">
                  <Clock className="h-3 w-3 stroke-[1.65px]" aria-hidden="true" />
                  {formatDurationLikeYoutube(item.duration)}
                </span>
                <span aria-hidden="true" className="text-foreground/20">
                  •
                </span>
                <span className="inline-flex min-w-0 items-center gap-1.5">
                  <Globe className="h-3 w-3 shrink-0 stroke-[1.65px]" aria-hidden="true" />
                  <span className="truncate">{languageLabel}</span>
                </span>
              </p>
            </div>
          </div>
          <div className="flex items-center justify-end gap-1">
            {failedBadge}
            <TranscriptHistoryActions {...props} />
          </div>
        </div>
      ) : (
        // Grid View
        <div className="flex min-h-[178px] h-full flex-col">
          <div className="flex min-w-0 items-center gap-3">
            <div className="live-recording-icon flex h-10 w-10 shrink-0 items-center justify-center rounded-[11px]">
              <Mic className="h-[18px] w-[18px] stroke-[1.65px]" aria-hidden="true" />
            </div>
            <TranscriptHistoryDate
              item={item}
              className="live-recording-date block min-w-0 truncate text-[12px] font-semibold leading-4 tracking-[-0.005em] tabular-nums text-foreground/75 transition-opacity duration-[var(--duration-quick)] motion-reduce:transition-none"
            />
          </div>
          <h3 className="mt-[18px] flex-1">
            <button
              type="button"
              className="line-clamp-3 w-full rounded-sm text-left font-heading text-[15px] font-medium leading-[1.52] tracking-[-0.009em] text-foreground outline-none transition-colors duration-[var(--duration-quick)] group-hover:text-primary focus-visible:ring-2 focus-visible:ring-ring/60 motion-reduce:transition-none"
            >
              {visibleSnippet}
            </button>
          </h3>
          <div className="mt-[18px] flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2 border-t border-foreground/[0.07] pt-3 text-ui-micro text-muted-foreground">
            <span className="inline-flex items-center gap-1.5 font-medium tabular-nums">
              <Clock className="h-3 w-3 stroke-[1.65px]" aria-hidden="true" />
              {formatDurationLikeYoutube(item.duration)}
            </span>
            <span className="inline-flex min-w-0 items-center gap-1.5 font-medium" title={languageLabel}>
              <Globe className="h-3 w-3 shrink-0 stroke-[1.65px]" aria-hidden="true" />
              <span className="truncate">{languageLabel}</span>
            </span>
            {failedBadge}
            <div className="live-recording-actions live-recording-actions--grid ml-auto flex items-center gap-1">
              <TranscriptHistoryActions {...props} />
            </div>
          </div>
        </div>
      )}
    </TranscriptHistoryCard>
  );
});

interface GlossyMicButtonProps {
  isActive: boolean;
  disabled?: boolean;
  busy?: boolean;
  label: string;
  wrapperRef: RefObject<HTMLDivElement | null>;
  rippleRef: RefObject<HTMLDivElement | null>;
  onToggle: () => void;
}

interface InputWarningAction {
  id: string;
  label: string;
  uri: string;
}

const INPUT_WARNING_ACTIONS_BY_CODE: Record<string, InputWarningAction[]> = {
  mic_level_very_low: [
    {
      id: "open_input_volume",
      label: "Open Input Volume",
      uri: "ms-settings:sound-defaultinputproperties",
    },
    {
      id: "open_microphone_privacy",
      label: "Check Microphone Privacy",
      uri: "ms-settings:privacy-microphone",
    },
    {
      id: "open_sound_settings",
      label: "Open Sound Settings",
      uri: "ms-settings:sound",
    },
  ],
};

function normalizeInputWarningActions(value: unknown): InputWarningAction[] {
  if (!Array.isArray(value)) return [];
  const normalized: InputWarningAction[] = [];
  for (const raw of value) {
    if (!raw || typeof raw !== "object") continue;
    const action = raw as Record<string, unknown>;
    const id = typeof action.id === "string" ? action.id.trim() : "";
    const label = typeof action.label === "string" ? action.label.trim() : "";
    const uri = typeof action.uri === "string" ? action.uri.trim() : "";
    if (!id || !label || !uri) continue;
    normalized.push({ id, label, uri });
  }
  return normalized;
}

function createWaveform(canvas: HTMLCanvasElement, barCount: number) {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const count = normalizeVisualizerBarCount(barCount);
  const primary = getComputedStyle(document.documentElement).getPropertyValue("--primary").trim() || "220 60% 50%";
  const center = (count - 1) / 2;
  const shapes = Array.from({ length: count }, (_, index) => 1 - ((index - center) / center) ** 2 * 0.65);
  let width = 0;
  let height = 0;
  let barWidth = 0;
  let gap = 0;
  let maxHeight = 0;
  let smoothed = 0;

  const resize = () => {
    const rect = canvas.getBoundingClientRect();
    width = Math.max(1, Math.floor(rect.width));
    height = Math.max(1, Math.floor(rect.height));
    const dpr = Math.max(1, Math.min(2, window.devicePixelRatio || 1));
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.fillStyle = `hsl(${primary})`;
    gap = Math.max(1, Math.min(4, width / (count * 6)));
    barWidth = Math.max(1, (width - gap * (count - 1)) / count);
    maxHeight = Math.max(8, height - 8);
  };
  resize();
  const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(resize);
  observer?.observe(canvas);
  window.addEventListener("resize", resize);

  return {
    draw(time: number, level: number) {
      smoothed = smoothed * 0.72 + level * 0.28;
      ctx.clearRect(0, 0, width, height);
      ctx.beginPath();
      for (let i = 0; i < count; i++) {
        const motion = 0.78 + Math.sin(time * 0.008 + i * 0.7) * 0.22;
        const size = Math.max(4, smoothed * maxHeight * shapes[i] * motion);
        ctx.roundRect(i * (barWidth + gap), (height - size) / 2, barWidth, size, barWidth / 2);
      }
      ctx.fill();
    },
    dispose() {
      observer?.disconnect();
      window.removeEventListener("resize", resize);
    },
  };
}

function addRipple(container: HTMLDivElement, gain: number) {
  if (container.childElementCount >= 5) container.firstElementChild?.remove();
  const ripple = document.createElement("span");
  ripple.className = "glossy-mic-ripple";
  ripple.style.setProperty("--scale-target", (1.3 + gain * 0.8).toFixed(3));
  ripple.style.setProperty("--ripple-alpha", (0.4 + gain * 0.5).toFixed(3));
  ripple.addEventListener("animationend", () => ripple.remove(), { once: true });
  container.append(ripple);
}

function useMicVisuals(active: boolean, recording: boolean, barCount: number) {
  const audioLevelRef = useRef(0);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const wrapperRef = useRef<HTMLDivElement>(null);
  const rippleRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const button = wrapperRef.current;
    const rings = rippleRef.current;
    const wave = recording && canvasRef.current ? createWaveform(canvasRef.current, barCount) : undefined;
    const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    const animateButton = active && !reduced;
    button?.style.setProperty("--audio-gain", active && reduced ? "0.350" : "0");
    if (!animateButton && !wave) return;

    let gain = 0;
    let lastRipple = 0;
    let lastFrame = 0;
    let frameId: number;
    function tick(now: number) {
      frameId = requestAnimationFrame(tick);
      if (now - lastFrame < 33) return;
      lastFrame = now;
      const raw = audioLevelRef.current;
      const level = overlayVisualizerLevelFromRms(raw > 1 ? raw / 100 : raw);
      wave?.draw(now, level);
      if (!animateButton) return;
      gain = gain * 0.75 + level * 0.25;
      button?.style.setProperty("--audio-gain", gain.toFixed(3));
      if (rings && gain > 0.25 && now - lastRipple > 350 - gain * 200) {
        addRipple(rings, gain);
        lastRipple = now;
      }
    }
    frameId = requestAnimationFrame(tick);
    return () => {
      cancelAnimationFrame(frameId);
      wave?.dispose();
      rings?.replaceChildren();
    };
  }, [active, recording, barCount]);

  return { audioLevelRef, canvasRef, wrapperRef, rippleRef };
}

const GlossyMicButton = memo(function GlossyMicButton({
  isActive,
  disabled = false,
  busy = false,
  label,
  wrapperRef,
  rippleRef,
  onToggle,
}: GlossyMicButtonProps) {
  return (
    <div ref={wrapperRef} className={`glossy-mic-wrapper ${isActive ? "is-recording" : ""}`}>
      <div className="glossy-mic-outer-ring">
        <div className="glossy-mic-trench">
          <div className="glossy-mic-pulse-glow" />
          <div ref={rippleRef} className="glossy-mic-ripple-container" aria-hidden="true" />
          <button
            type="button"
            id="live-mic-toggle-button"
            className="glossy-mic-central-button"
            onClick={onToggle}
            disabled={disabled}
            aria-busy={busy}
            aria-label={label}
          >
            <span className="glossy-mic-layer glossy-mic-idle-layer" />
            <span className="glossy-mic-layer glossy-mic-recording-layer" />
            <span className="glossy-mic-layer glossy-mic-flare-layer" />
            <span className="glossy-mic-gloss-highlight" />
            <Mic className="glossy-mic-icon" />
          </button>
        </div>
      </div>
    </div>
  );
});

interface LiveMicStageProps {
  onSessionFinished: () => void;
}

// Recording controls, live text, elapsed time and warnings update at stream
// cadence; keep them inside this boundary so they never reconcile history.
const LiveMicStage = memo(function LiveMicStage({ onSessionFinished }: LiveMicStageProps) {
  const { t } = useI18n();
  const { checkNow: checkBackendStatus } = useBackendActions();
  const queryClient = useQueryClient();
  const recordingHotkey = useRecordingHotkey();
  const [isRecording, setIsRecording] = useState(false);
  const [recordingState, setRecordingState] = useState<LiveRecordingState>("idle");
  const [micStartPending, setMicStartPending] = useState(false);
  const [nativeCleanupPending, setNativeCleanupPending] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [status, setStatus] = useState<string>("Stopped");
  const [inputWarning, setInputWarning] = useState("");
  const [inputWarningActions, setInputWarningActions] = useState<InputWarningAction[]>([]);
  const [finalText, setFinalText] = useState("");
  const [interimText, setInterimText] = useState("");
  const [visualizerBarCount, setVisualizerBarCount] = useState(DEFAULT_VISUALIZER_BAR_COUNT);
  const [toggleAction, setToggleAction] = useState<"start" | "stop" | null>(null);
  const toggleRequestInFlightRef = useRef(false);
  const recordingStartedAtMsRef = useRef<number | null>(null);
  const transcriptScrollRef = useRef<HTMLDivElement | null>(null);
  const hasActiveSession =
    nativeCleanupPending ||
    micStartPending ||
    recordingState === "initializing" ||
    recordingState === "recording" ||
    recordingState === "finalizing";
  const isMicCaptureActive =
    nativeCleanupPending || recordingState === "initializing" || recordingState === "recording";
  const { audioLevelRef, canvasRef, wrapperRef, rippleRef } = useMicVisuals(
    isMicCaptureActive,
    isRecording,
    visualizerBarCount,
  );
  const isPreparing = recordingState === "initializing";
  const isTranscribing = recordingState === "finalizing";
  const activeSessionIdRef = useRef<string | null>(null);
  const pendingSnapshotRef = useRef<ReturnType<typeof createLiveMicSnapshotFence> | null>(null);
  const finalTextRevisionRef = useRef({ revision: 0, sessionId: null as string | null });
  const interimTextRevisionRef = useRef({ revision: 0, sessionId: null as string | null });

  const refreshVisualizerBarCount = useCallback(async (signal?: AbortSignal) => {
    try {
      const count = await loadVisualizerBarCount(signal);
      setVisualizerBarCount(count);
    } catch (e: any) {
      if (e?.name !== "AbortError") {
        setVisualizerBarCount(DEFAULT_VISUALIZER_BAR_COUNT);
      }
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void refreshVisualizerBarCount(controller.signal);
    return () => controller.abort();
  }, [refreshVisualizerBarCount]);

  useEffect(() => {
    if (!isRecording) return;
    if (recordingStartedAtMsRef.current === null) {
      recordingStartedAtMsRef.current = Date.now();
    }
    const syncElapsed = () => {
      const startedAt = recordingStartedAtMsRef.current ?? Date.now();
      setElapsed(Math.max(0, Math.floor((Date.now() - startedAt) / 1000)));
    };
    syncElapsed();
    const interval = window.setInterval(syncElapsed, 500);
    return () => window.clearInterval(interval);
  }, [isRecording]);

  useEffect(() => {
    if (!isRecording || !transcriptScrollRef.current) return;
    const frame = window.requestAnimationFrame(() => {
      const transcript = transcriptScrollRef.current;
      if (transcript) transcript.scrollTop = transcript.scrollHeight;
    });
    return () => window.cancelAnimationFrame(frame);
  }, [finalText, interimText, isRecording]);

  const applyInputWarning = useCallback((message: unknown, code: unknown, actions: unknown) => {
    const normalizedMessage = String(message || "").trim();
    setInputWarning(normalizedMessage);
    if (!normalizedMessage) {
      setInputWarningActions([]);
      return;
    }

    const normalizedActions = normalizeInputWarningActions(actions);
    if (normalizedActions.length > 0) {
      setInputWarningActions(normalizedActions);
      return;
    }

    const normalizedCode = typeof code === "string" ? code.trim() : "";
    const fallback = INPUT_WARNING_ACTIONS_BY_CODE[normalizedCode] || [];
    setInputWarningActions(fallback.map((action) => ({ ...action })));
  }, []);

  const applyBackendStateSnapshot = useCallback(
    (state: BackendLiveStateSnapshot, { preserveFinalText = false, preserveInterimText = false } = {}) => {
      const previousSessionId = activeSessionIdRef.current;
      if (typeof state.sessionId === "string" && state.sessionId) {
        activeSessionIdRef.current = state.sessionId;
      } else if (!state.listening) {
        activeSessionIdRef.current = null;
      }
      const newSession = activeSessionIdRef.current !== null && previousSessionId !== activeSessionIdRef.current;
      if (newSession) {
        recordingStartedAtMsRef.current = null;
        setElapsed(0);
      }

      const nextState = coerceRecordingState(state.recordingState, state.listening ? "recording" : "idle");
      setMicStartPending(state.micStartPending === true);
      setNativeCleanupPending(state.nativeCleanupPending === true);
      setRecordingState(nextState);
      setIsRecording(nextState === "recording");
      if (nextState === "recording") {
        const current = state.current as Record<string, unknown> | null | undefined;
        const rawStartedAt = String(current?.processingStartedAt || current?.createdAt || "");
        const startedAtMs = Date.parse(rawStartedAt);
        if (Number.isFinite(startedAtMs)) {
          recordingStartedAtMsRef.current = startedAtMs;
        } else if (recordingStartedAtMsRef.current === null) {
          recordingStartedAtMsRef.current = Date.now();
        }
      }
      if (nextState !== "recording") {
        audioLevelRef.current = 0;
      }
      setStatus(state.status || "Stopped");
      applyInputWarning(state.inputWarning, state.inputWarningCode, state.inputWarningActions);
      if (typeof state.current?.content === "string" || newSession) {
        if (!preserveFinalText) setFinalText(String(state.current?.content || ""));
        if (!preserveInterimText) setInterimText("");
      }
    },
    [applyInputWarning, audioLevelRef],
  );

  const handleInputWarningAction = useCallback(
    (action: InputWarningAction) => {
      try {
        const normalizedUri = String(action.uri || "")
          .trim()
          .toLowerCase();
        if (!normalizedUri.startsWith("ms-settings:")) {
          throw new Error("Unsupported settings URI scheme");
        }
        window.location.href = action.uri;
      } catch (e: any) {
        toast({
          title: t("Could not open settings"),
          description: t(String(e?.message || e || "Please open Windows Sound settings manually.")),
          duration: 4000,
        });
      }
    },
    [t],
  );

  // WebSocket with auto-reconnection
  const handleWsMessage = useCallback(
    (msg: ScriberWebSocketMessage) => {
      if (!msg || typeof msg !== "object") return;
      const msgSessionId = typeof msg.sessionId === "string" ? msg.sessionId : null;
      const activeSessionId = activeSessionIdRef.current;
      const ownsSession = !msgSessionId || !activeSessionId || msgSessionId === activeSessionId;
      if (msg.type === "state" || msg.type === "session_started" || ownsSession) {
        pendingSnapshotRef.current?.observe(msg);
      }

      switch (msg.type) {
        case "state":
          applyBackendStateSnapshot(msg);
          break;
        case "status":
          if (msgSessionId && activeSessionId && msgSessionId !== activeSessionId) {
            break;
          }
          {
            const nextState = coerceRecordingState(msg.recordingState, msg.listening ? "recording" : "idle");
            if (typeof msg.micStartPending === "boolean") {
              setMicStartPending(msg.micStartPending);
            }
            if (typeof msg.nativeCleanupPending === "boolean") {
              setNativeCleanupPending(msg.nativeCleanupPending);
            }
            setRecordingState(nextState);
            setIsRecording(nextState === "recording");
            if (nextState !== "recording") {
              audioLevelRef.current = 0;
            }
          }
          setStatus(msg.status || "Stopped");
          applyInputWarning(msg.inputWarning, msg.inputWarningCode, msg.inputWarningActions);
          break;
        case "audio_level":
          if (msgSessionId && activeSessionId && msgSessionId !== activeSessionId) {
            break;
          }
          audioLevelRef.current = Number(msg.rms) || 0;
          break;
        case "input_warning":
          if (msgSessionId && activeSessionId && msgSessionId !== activeSessionId) {
            break;
          }
          if (msg.active) {
            applyInputWarning(msg.message || "Microphone input level is very low.", msg.code, msg.actions);
          } else {
            applyInputWarning("", "", []);
          }
          break;
        case "transcript":
          if (msgSessionId && activeSessionId && msgSessionId !== activeSessionId) {
            break;
          }
          if (msg.isFinal) {
            finalTextRevisionRef.current = {
              revision: finalTextRevisionRef.current.revision + 1,
              sessionId: msgSessionId,
            };
            interimTextRevisionRef.current = {
              revision: interimTextRevisionRef.current.revision + 1,
              sessionId: msgSessionId,
            };
            if (msg.content) {
              setFinalText(String(msg.content));
              setInterimText("");
              break;
            }
            const t = String(msg.text || "").trim();
            if (t) setFinalText((prev) => (prev ? `${prev} ${t}` : t));
            setInterimText("");
          } else {
            interimTextRevisionRef.current = {
              revision: interimTextRevisionRef.current.revision + 1,
              sessionId: msgSessionId,
            };
            setInterimText(String(msg.text || ""));
          }
          break;
        case "session_started":
          if (msgSessionId) {
            activeSessionIdRef.current = msgSessionId;
          }
          audioLevelRef.current = 0;
          setMicStartPending(false);
          recordingStartedAtMsRef.current = Date.now();
          setElapsed(0);
          setRecordingState("initializing");
          setIsRecording(false);
          setStatus("Preparing microphone...");
          applyInputWarning("", "", []);
          setFinalText("");
          setInterimText("");
          break;
        case "transcribing":
          if (msgSessionId && activeSessionId && msgSessionId !== activeSessionId) {
            break;
          }
          audioLevelRef.current = 0;
          setRecordingState("finalizing");
          setIsRecording(false);
          setStatus("Transcribing...");
          break;
        case "session_finished":
          if (msgSessionId && activeSessionId && msgSessionId !== activeSessionId) {
            break;
          }
          activeSessionIdRef.current = null;
          audioLevelRef.current = 0;
          setRecordingState("idle");
          setIsRecording(false);
          setStatus("Stopped");
          applyInputWarning("", "", []);
          if (msg.session?.content) {
            setFinalText(String(msg.session.content));
            setInterimText("");
          }
          onSessionFinished();
          break;
        case "error":
          if (msgSessionId && activeSessionId && msgSessionId !== activeSessionId) {
            break;
          }
          showRecordingErrorToast(toast, msg);
          if (!msgSessionId && activeSessionId) {
            // Sessionless errors are rejected starts; the displayed session,
            // for example a transcript still finalizing, is unaffected.
            break;
          }
          audioLevelRef.current = 0;
          setRecordingState("idle");
          setIsRecording(false);
          setStatus("Stopped");
          applyInputWarning("", "", []);
          break;
        case "settings_updated":
          void refreshVisualizerBarCount();
          // The hotkey hint reads the shared settings cache.
          void queryClient.invalidateQueries({ queryKey: ["/api/settings"], exact: true });
          break;
        default:
          break;
      }
    },
    [
      applyBackendStateSnapshot,
      applyInputWarning,
      audioLevelRef,
      onSessionFinished,
      queryClient,
      refreshVisualizerBarCount,
    ],
  );

  // PERFORMANCE: Uses singleton WebSocket connection (shared across all pages)
  const { isConnected } = useSharedWebSocket(handleWsMessage, "audio_level");

  useEffect(() => {
    // Route navigation does not reconnect the shared socket or replay its
    // initial state. Hydrate once; later WebSocket events stay authoritative.
    const controller = new AbortController();
    const snapshotFence = createLiveMicSnapshotFence();
    pendingSnapshotRef.current = snapshotFence;
    const finalTextRevision = finalTextRevisionRef.current.revision;
    const interimTextRevision = interimTextRevisionRef.current.revision;
    void (async () => {
      try {
        const res = await fetchWithTimeout(
          apiUrl("/api/state"),
          { credentials: "include", signal: controller.signal },
          5_000,
        );
        if (!res.ok) return;
        const state = (await res.json()) as BackendStateResponse;
        if (controller.signal.aborted || !snapshotFence.acceptsSnapshot(state)) return;
        applyBackendStateSnapshot(state, {
          preserveFinalText:
            finalTextRevision !== finalTextRevisionRef.current.revision &&
            (!finalTextRevisionRef.current.sessionId || finalTextRevisionRef.current.sessionId === state.sessionId),
          preserveInterimText:
            interimTextRevision !== interimTextRevisionRef.current.revision &&
            (!interimTextRevisionRef.current.sessionId || interimTextRevisionRef.current.sessionId === state.sessionId),
        });
      } catch {
        // The shared socket and disconnected-session reconciliation can recover.
      } finally {
        if (pendingSnapshotRef.current === snapshotFence) pendingSnapshotRef.current = null;
      }
    })();
    return () => {
      controller.abort();
      if (pendingSnapshotRef.current === snapshotFence) pendingSnapshotRef.current = null;
    };
  }, [applyBackendStateSnapshot]);

  useEffect(() => {
    // The shared WebSocket sends an authoritative state snapshot on connect
    // and all subsequent live state transitions. Poll only while an active
    // session has lost that connection; otherwise this endpoint repeatedly
    // serializes and parses the complete, growing transcript for no benefit.
    if (!hasActiveSession || isConnected) {
      return;
    }

    let cancelled = false;
    let requestInFlight = false;
    const controller = new AbortController();
    const reconcileBackendState = async () => {
      if (requestInFlight) return;
      requestInFlight = true;
      try {
        const res = await fetchWithTimeout(
          apiUrl("/api/state"),
          { credentials: "include", signal: controller.signal },
          5_000,
        );
        if (!res.ok) return;
        const state = (await res.json()) as BackendStateResponse;
        if (cancelled) return;
        applyBackendStateSnapshot(state);
      } catch {
        // WebSocket remains authoritative; this repairs missed terminal states and reconnect gaps.
      } finally {
        requestInFlight = false;
      }
    };

    const firstCheck = window.setTimeout(reconcileBackendState, 750);
    const interval = window.setInterval(reconcileBackendState, 2000);
    return () => {
      cancelled = true;
      controller.abort();
      window.clearTimeout(firstCheck);
      window.clearInterval(interval);
    };
  }, [applyBackendStateSnapshot, hasActiveSession, isConnected]);

  const formatTime = (seconds: number) => {
    const hours = Math.floor(seconds / 3600);
    const mins = Math.floor((seconds % 3600) / 60);
    const secs = seconds % 60;
    const clock = `${mins.toString().padStart(2, "0")}:${secs.toString().padStart(2, "0")}`;
    return hours > 0 ? `${hours.toString().padStart(2, "0")}:${clock}` : clock;
  };

  const handleToggle = useCallback(async () => {
    if (toggleRequestInFlightRef.current) return;
    toggleRequestInFlightRef.current = true;
    const action = isMicCaptureActive || micStartPending ? "stop" : "start";
    setToggleAction(action);
    if (action === "start") {
      recordingStartedAtMsRef.current = Date.now();
      setElapsed(0);
    }
    try {
      if (action === "stop") {
        await requestLiveMicStop();
      } else {
        const benchmarkActivationMarker = await captureBenchmarkButtonActivationMarker();
        await requestLiveMicStart(benchmarkActivationMarker);
      }
    } catch (error) {
      presentLiveMicControlFailure(error, {
        toast,
        checkBackendStatus,
      });
    } finally {
      toggleRequestInFlightRef.current = false;
      setToggleAction(null);
    }
  }, [checkBackendStatus, isMicCaptureActive, micStartPending]);

  const stageStatusLabel =
    toggleAction === "start"
      ? t("Starting")
      : toggleAction === "stop"
        ? t("Stopping")
        : nativeCleanupPending
          ? t("Stopping")
          : micStartPending
            ? t("Preparing next recording")
            : isRecording
              ? t("Listening")
              : isPreparing
                ? t("Preparing microphone")
                : isTranscribing
                  ? t("Transcribing")
                  : isConnected
                    ? t("Ready")
                    : t("Offline");

  const stageStatusHint =
    toggleAction === "start"
      ? t("Connecting to your input device")
      : toggleAction === "stop"
        ? t("Saving your recording")
        : nativeCleanupPending
          ? t("Use the microphone button to stop")
          : micStartPending
            ? t("Starts as soon as the microphone is ready")
            : isRecording
              ? t("Use the microphone button to stop")
              : isPreparing
                ? t("Connecting to your input device")
                : isTranscribing
                  ? t("You can start your next recording now")
                  : isConnected
                    ? t("Use the microphone button to start")
                    : t("Reconnecting to Scriber");

  const isReadyToStart =
    toggleAction === null &&
    !nativeCleanupPending &&
    !micStartPending &&
    !isRecording &&
    !isPreparing &&
    !isTranscribing &&
    isConnected;
  const hotkeyKeys = hotkeyKeyLabels(recordingHotkey?.hotkey, t);
  const stageHint =
    isReadyToStart && hotkeyKeys.length > 0 ? (
      <span data-testid="live-mic-hotkey-hint">
        <HotkeySentence
          template={
            recordingHotkey?.mode === "push_to_talk"
              ? t("Hold {{hotkey}} or use the microphone button")
              : t("Start with {{hotkey}} or the microphone button")
          }
          keys={hotkeyKeys}
        />
      </span>
    ) : (
      stageStatusHint
    );

  return (
    <section className="live-mic-stage-shell">
      <div className="live-mic-stage-core">
        <div className="live-mic-control-deck relative flex min-h-[270px] flex-col items-center justify-center px-6 py-6 lg:min-h-0 lg:py-7">
          <div className="absolute left-5 top-5 inline-flex items-center gap-2 rounded-full bg-white/75 px-2.5 py-1.5 text-[11px] font-semibold text-slate-600 shadow-[inset_0_0_0_1px_rgba(15,23,42,0.06)] dark:bg-[var(--live-card)] dark:text-slate-300">
            <span
              className={`h-2 w-2 rounded-full ${
                isRecording
                  ? "bg-red-500 shadow-[0_0_0_4px_rgba(239,68,68,0.12)]"
                  : toggleAction !== null || micStartPending || isPreparing || isTranscribing
                    ? "bg-amber-400"
                    : isConnected
                      ? "bg-emerald-500"
                      : "bg-slate-400"
              }`}
              aria-hidden="true"
            />
            {stageStatusLabel}
          </div>

          <div className="flex flex-col items-center justify-center gap-3 pt-5">
            {/* Controls */}
            <GlossyMicButton
              isActive={isMicCaptureActive}
              disabled={toggleAction !== null || (!isConnected && !isMicCaptureActive && !micStartPending)}
              busy={toggleAction !== null || micStartPending || isPreparing}
              label={
                toggleAction === "start"
                  ? t("Starting recording")
                  : toggleAction === "stop"
                    ? t("Stopping recording")
                    : micStartPending
                      ? t("Cancel next recording")
                      : isMicCaptureActive
                        ? t("Stop recording")
                        : isTranscribing
                          ? t("Start next recording")
                          : t("Start recording")
              }
              wrapperRef={wrapperRef}
              rippleRef={rippleRef}
              onToggle={handleToggle}
            />

            <div className="flex min-h-11 flex-col items-center justify-center gap-0.5">
              <p className="live-mic-stage-hint text-center text-[12px] font-medium text-foreground/85">{stageHint}</p>
              <p
                className={`font-mono text-[13px] font-semibold tabular-nums transition-colors duration-200 ${isMicCaptureActive ? "text-red-500" : "text-muted-foreground"}`}
              >
                {formatTime(elapsed)}
              </p>
            </div>
          </div>
        </div>

        <div className="live-mic-transcript-deck flex min-w-0 flex-col p-5 md:p-6 lg:p-7">
          <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
            <div>
              <h2 className="font-heading text-[18px] font-semibold tracking-[-0.015em] text-foreground">
                {!hasActiveSession && finalText ? t("Last transcript") : t("Live transcript")}
              </h2>
              <p className="mt-1 text-[11.5px] leading-4 text-muted-foreground">
                {!hasActiveSession && finalText
                  ? t("Saved to Recent recordings.")
                  : t("Speech appears here while you record.")}
              </p>
            </div>
            {(micStartPending || isPreparing || isTranscribing) && (
              <span className="inline-flex items-center gap-1.5 rounded-full bg-amber-50 px-2.5 py-1 text-ui-micro font-semibold text-amber-700 dark:bg-amber-950/40 dark:text-amber-300">
                <WavePhysicsLoader size="micro" />
                {stageStatusLabel}
              </span>
            )}
          </div>

          {/* Live text sits directly on the transcript column; no inset well. */}
          <div className="live-mic-transcript-surface flex min-h-[140px] flex-1 text-left md:min-h-[168px]">
            <p className="sr-only" role="status" aria-live="polite" aria-atomic="true">
              {micStartPending
                ? t("Next recording queued. Starts as soon as the microphone is ready.")
                : isRecording
                  ? t("Recording started.")
                  : isPreparing
                    ? t("Preparing microphone.")
                    : isTranscribing
                      ? t("Transcribing recording.")
                      : t("Recording stopped.")}
            </p>
            <div
              ref={transcriptScrollRef}
              data-testid="live-mic-transcript-output"
              className="relative max-h-[228px] w-full overflow-y-auto overscroll-contain pr-1"
              aria-label={!hasActiveSession && finalText ? t("Last saved transcript") : t("Live transcript")}
            >
              {isRecording || finalText || interimText ? (
                <p className="max-w-[70ch] text-[17px] font-medium leading-relaxed md:text-[19px]">
                  {finalText || interimText ? (
                    <>
                      <span className="text-foreground/90">{finalText}</span>
                      {interimText && (
                        <span className="text-muted-foreground italic">
                          {finalText ? " " : ""}
                          {interimText}
                        </span>
                      )}
                    </>
                  ) : isRecording ? (
                    <span className="text-foreground/90">{localizedLiveStatus(status, "Listening", t)}…</span>
                  ) : (
                    <span className="text-muted-foreground">{t("No speech was detected.")}</span>
                  )}
                </p>
              ) : isPreparing || isTranscribing ? (
                <p className="text-[14px] text-muted-foreground">
                  {localizedLiveStatus(status, isTranscribing ? "Transcribing..." : "Preparing microphone...", t)}
                </p>
              ) : (
                <p className="live-mic-transcript-placeholder text-[17px] font-medium leading-relaxed md:text-[19px]">
                  {t("No speech captured yet.")}
                </p>
              )}
            </div>
          </div>

          {isRecording && inputWarning && (
            <div
              className="mt-3 space-y-3 rounded-xl border border-amber-400/30 bg-amber-500/10 px-4 py-3 text-sm text-amber-700 dark:text-amber-200"
              role="alert"
            >
              <p>{t(inputWarning)}</p>
              {inputWarningActions.length > 0 && (
                <div className="flex flex-wrap gap-2">
                  {inputWarningActions.map((action) => (
                    <Button
                      key={`${action.id}-${action.uri}`}
                      type="button"
                      variant="secondary"
                      size="sm"
                      className="h-8 bg-amber-200/15 text-amber-800 hover:bg-amber-200/25 dark:text-amber-100"
                      onClick={() => handleInputWarningAction(action)}
                    >
                      {t(action.label)}
                    </Button>
                  ))}
                </div>
              )}
            </div>
          )}

          {isRecording ? (
            <div className="live-mic-signal-bed mt-3 overflow-hidden rounded-lg px-1">
              <canvas
                ref={canvasRef}
                className="h-12 w-full md:h-16"
                aria-label={t("Recording audio level")}
                role="img"
              />
            </div>
          ) : null}
        </div>
      </div>
    </section>
  );
});

export default function LiveMic() {
  const { t } = useI18n();
  const {
    debouncedSearch,
    searchValue: searchQuery,
    setSearchValue: setSearchQuery,
    setViewMode,
    viewMode,
  } = useTranscriptHistoryPanelState({ defaultViewMode: "grid" });
  const { cardProps, refreshHistory } = useTranscriptHistoryActions("mic", viewMode);
  const transcriptsQuery = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type: "mic", q: debouncedSearch });
  const transcripts = transcriptsQuery.items;
  const historyLocalDay = new Date().toDateString();
  const historyReferenceTime = useMemo(() => {
    void historyLocalDay;
    return new Date();
  }, [historyLocalDay]);
  const getTranscriptHistoryGroup = useCallback(
    (item: TranscriptHistoryItem) => transcriptHistoryPeriod(item.createdAt, historyReferenceTime),
    [historyReferenceTime],
  );

  const renderHistoryItem = useCallback(
    (item: TranscriptHistoryItem) => <TranscriptCard {...cardProps(item)} />,
    [cardProps],
  );

  return (
    <div
      className="app-page-shell live-mic-page px-4 py-5 md:px-6 md:py-6"
      data-page-accent="voice"
      data-page-shell="live-mic"
    >
      <PageIntro
        eyebrow={t("Voice capture")}
        title={t("Live transcription")}
        description={t("Capture thoughts or longer dictation and watch the transcript appear as you speak.")}
        accent="voice"
      />

      <div className="space-y-7">
        <LiveMicStage onSessionFinished={refreshHistory} />

        {/* History Section */}
        <section className="live-mic-history space-y-4 pb-2">
          <TranscriptionHistoryToolbar
            title={t("Recent recordings")}
            description={t("Search, copy, or reopen your latest dictations.")}
            total={transcriptsQuery.total}
            itemLabel={transcriptsQuery.total === 1 ? t("recording") : t("recordings")}
            searchValue={searchQuery}
            onSearchChange={setSearchQuery}
            searchPlaceholder={t("Search recordings…")}
            searchAriaLabel={t("Search recording history")}
            clearSearchLabel={t("Clear recording search")}
            viewMode={viewMode}
            onViewModeChange={setViewMode}
          />

          <TranscriptHistoryPanel
            viewMode={viewMode}
            isLoading={transcriptsQuery.isLoading}
            isError={transcriptsQuery.isError}
            isEmpty={transcripts.length === 0}
            searchTerm={debouncedSearch}
            errorTitle={t("Could not load recordings")}
            errorDescription={t("Please retry loading your recording history.")}
            onRetry={() => void transcriptsQuery.refetch()}
            noMatchesState={
              <p className="py-8 text-center text-muted-foreground">
                {t("No recordings match “{{query}}”", { query: debouncedSearch })}
              </p>
            }
            emptyState={<EmptyState type="mic" />}
          >
            <VirtualTranscriptHistory
              items={transcripts}
              viewMode={viewMode}
              getItemKey={transcriptHistoryItemKey}
              getItemGroup={getTranscriptHistoryGroup}
              estimateListRowHeight={108}
              estimateGridRowHeight={230}
              hasMore={transcriptsQuery.hasNextPage}
              isLoadingMore={transcriptsQuery.isFetchingNextPage}
              onLoadMore={transcriptsQuery.fetchNextPage}
              renderItem={renderHistoryItem}
            />
          </TranscriptHistoryPanel>
        </section>
      </div>
    </div>
  );
}
