import { useEffect, useState, useCallback, memo, useMemo, useRef } from "react";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { Link } from "wouter";
import { AudioLines, CalendarClock, Clock, Globe, Mic, Square } from "lucide-react";
import { useActiveMeeting } from "@/lib/active-meeting-query";
import { Button } from "@/components/ui/button";
import {
  TranscriptHistoryActions,
  TranscriptHistoryCard,
  TranscriptHistoryDate,
} from "@/components/transcript-history-card";
import { useTranscriptHistoryActions, type TranscriptHistoryCardProps } from "@/hooks/use-transcript-history-actions";
import { RecordingHeader } from "@/components/live-mic/RecordingHeader";
import { RecordingPreferences } from "@/components/live-mic/RecordingPreferences";
import { LiveTranscript } from "@/components/live-mic/LiveTranscript";
import { SoundRibbon } from "@/components/live-mic/SoundRibbon";
import { TranscriptHistoryPanel } from "@/components/transcript-history-panel";
import { useQueryClient } from "@tanstack/react-query";
import type { BackendStateResponse, TranscriptHistoryItem } from "@/lib/api-types";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { toast } from "@/hooks/use-toast";
import { onTranscriptDeleted } from "@/lib/transcript-cache";
import { isFailureOnlyContent } from "@/lib/request-errors";
import { showRecordingErrorToast } from "@/lib/recording-error-toast";
import { useTranscriptHistoryPanelState } from "@/hooks/use-transcript-history-panel-state";
import { formatDurationLikeYoutube } from "@/lib/duration";
import { normalizeVisualizerBarCount } from "@/lib/visualizer-settings";
import { LANGUAGE_OPTIONS } from "@/lib/transcription-options";
import { useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import { transcriptHistoryPeriod } from "@/lib/transcript-history-period";
import { useLiveMicCommand } from "@/contexts/LiveMicContext";
import { createLiveMicSnapshotFence } from "@/lib/runtime-message-state";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { useMicMeter } from "@/hooks/use-mic-meter";
import { HotkeyKeycaps, HotkeySentence } from "@/components/hotkey-keycaps";
import { hotkeyKeyLabels } from "@/lib/hotkey-labels";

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
  return t(LANGUAGE_OPTIONS.find((option) => option.value === baseCode)?.label || source);
}

// Memoized TranscriptCard to prevent unnecessary re-renders
const TranscriptCard = memo(function TranscriptCard(props: TranscriptHistoryCardProps) {
  const { item } = props;
  const { t } = useI18n();
  const languageLabel = localizedTranscriptLanguage(item.language, t);
  const failed = item.status === "failed";
  const snippet = (item.preview || "").trim();
  const visibleSnippet =
    snippet && snippet !== item.title
      ? snippet
      : item.status === "processing" || item.status === "recording"
        ? t(item.step || "Transcription in progress")
        : item.title.trim() || t("No transcript preview available");

  return (
    <TranscriptHistoryCard {...props} className="live-recording-card">
      <div className="history-date">
        <AudioLines className="size-4 shrink-0 text-primary" aria-hidden="true" />
        <TranscriptHistoryDate item={item} className="live-recording-date tabular-nums" />
        {failed && <span className="history-failed">{t("Failed")}</span>}
      </div>
      <h3 className="history-title">
        <button type="button">{visibleSnippet}</button>
      </h3>
      <div className="history-meta">
        <span className="inline-flex items-center gap-1.5 tabular-nums">
          <Clock className="size-3.5" aria-hidden="true" />
          {formatDurationLikeYoutube(item.duration)}
        </span>
        <span className="inline-flex min-w-0 items-center gap-1.5" title={languageLabel}>
          <Globe className="size-3.5 shrink-0" aria-hidden="true" />
          <span className="truncate">{languageLabel}</span>
        </span>
      </div>
      <TranscriptHistoryActions {...props} />
    </TranscriptHistoryCard>
  );
});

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

interface LiveMicStageProps {
  onSessionFinished: () => void;
}

// Recording controls, live text, elapsed time and warnings update at stream
// cadence; keep them inside this boundary so they never reconcile history.
const LiveMicStage = memo(function LiveMicStage({ onSessionFinished }: LiveMicStageProps) {
  const { t } = useI18n();
  const { pending: toggleAction, run } = useLiveMicCommand();
  const queryClient = useQueryClient();
  const settings = useRecordingSettings();
  const meeting = useActiveMeeting();
  const [recordingState, setRecordingState] = useState<LiveRecordingState>("idle");
  const isRecording = recordingState === "recording";
  const [micStartPending, setMicStartPending] = useState(false);
  const [nativeCleanupPending, setNativeCleanupPending] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [status, setStatus] = useState<string>("Stopped");
  const [inputWarning, setInputWarning] = useState("");
  const [inputWarningActions, setInputWarningActions] = useState<InputWarningAction[]>([]);
  const [finalText, setFinalText] = useState("");
  const [interimText, setInterimText] = useState("");
  const [lastTranscriptId, setLastTranscriptId] = useState("");
  const recordingStartedAtMsRef = useRef<number | null>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const hasActiveSession =
    nativeCleanupPending ||
    micStartPending ||
    recordingState === "initializing" ||
    recordingState === "recording" ||
    recordingState === "finalizing";
  const isMicCaptureActive =
    nativeCleanupPending || recordingState === "initializing" || recordingState === "recording";
  const { updateLevel, canvasRef, haloRef } = useMicMeter(
    isRecording,
    normalizeVisualizerBarCount(settings?.visualizerBarCount),
  );
  const isPreparing = recordingState === "initializing";
  const isTranscribing = recordingState === "finalizing";
  // Finishing, deleting or reconnecting must not let an older provider own the preview.
  const previewRef = useRef<{ sessionId: string | null; transcriptId: string; closed: boolean }>({
    sessionId: null,
    transcriptId: "",
    closed: false,
  });
  const beginPreview = useCallback((sessionId: string | null) => {
    previewRef.current = { sessionId, transcriptId: sessionId ?? "", closed: false };
    setLastTranscriptId("");
    recordingStartedAtMsRef.current = null;
    setElapsed(0);
  }, []);
  useEffect(
    () =>
      onTranscriptDeleted(queryClient, (id) => {
        if (previewRef.current.transcriptId !== id) return;
        previewRef.current.closed = true;
        setLastTranscriptId("");
        setFinalText("");
        setInterimText("");
      }),
    [queryClient],
  );
  const pendingSnapshotRef = useRef<ReturnType<typeof createLiveMicSnapshotFence> | null>(null);
  const finalTextRevisionRef = useRef({ revision: 0, sessionId: null as string | null });
  const interimTextRevisionRef = useRef({ revision: 0, sessionId: null as string | null });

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
      const sessionId = state.sessionId || String(state.current?.id ?? "") || null;
      const newSession = sessionId !== null && sessionId !== previewRef.current.sessionId;
      if (newSession) beginPreview(sessionId);

      const nextState = coerceRecordingState(state.recordingState, state.listening ? "recording" : "idle");
      setMicStartPending(state.micStartPending === true);
      setNativeCleanupPending(state.nativeCleanupPending === true);
      setRecordingState(nextState);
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
        updateLevel(0);
      }
      setStatus(state.status || "Stopped");
      applyInputWarning(state.inputWarning, state.inputWarningCode, state.inputWarningActions);
      if (!previewRef.current.closed && (typeof state.current?.content === "string" || newSession)) {
        if (!preserveFinalText) setFinalText(String(state.current?.content || ""));
        if (!preserveInterimText) setInterimText("");
      }
    },
    [applyInputWarning, beginPreview, updateLevel],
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
      const preview = previewRef.current;
      const activeSessionId = preview.closed ? null : preview.sessionId;
      if (
        msg.type === "status" &&
        msgSessionId &&
        !activeSessionId &&
        preview.sessionId !== msgSessionId &&
        (msg.listening || msg.recordingState === "initializing" || msg.recordingState === "recording")
      ) {
        // A tab can open after session_started but before the initial state read completes.
        beginPreview(msgSessionId);
        setFinalText("");
        setInterimText("");
      } else if (msg.type !== "state" && msg.type !== "session_started" && msg.type !== "settings_updated") {
        if (msgSessionId && preview.sessionId && msgSessionId !== preview.sessionId) return;
        if (
          preview.closed &&
          (msg.type === "transcript" ||
            msg.type === "session_finished" ||
            msg.type === "transcribing" ||
            (msg.type === "status" && msg.listening && !msg.nativeCleanupPending))
        )
          return;
      }
      pendingSnapshotRef.current?.observe(msg);

      switch (msg.type) {
        case "state":
          applyBackendStateSnapshot(msg);
          break;
        case "status":
          {
            const nextState = coerceRecordingState(msg.recordingState, msg.listening ? "recording" : "idle");
            if (typeof msg.micStartPending === "boolean") {
              setMicStartPending(msg.micStartPending);
            }
            if (typeof msg.nativeCleanupPending === "boolean") {
              setNativeCleanupPending(msg.nativeCleanupPending);
            }
            setRecordingState(nextState);
            if (nextState !== "recording") {
              updateLevel(0);
            }
          }
          setStatus(msg.status || "Stopped");
          applyInputWarning(msg.inputWarning, msg.inputWarningCode, msg.inputWarningActions);
          break;
        case "audio_level":
          updateLevel(Number(msg.rms) || 0);
          break;
        case "input_warning":
          if (msg.active) {
            applyInputWarning(msg.message || "Microphone input level is very low.", msg.code, msg.actions);
          } else {
            applyInputWarning("", "", []);
          }
          break;
        case "transcript":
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
          beginPreview(msgSessionId);
          updateLevel(0);
          setMicStartPending(false);
          setRecordingState("initializing");
          setStatus("Preparing microphone...");
          applyInputWarning("", "", []);
          setFinalText("");
          setInterimText("");
          break;
        case "transcribing":
          updateLevel(0);
          setRecordingState("finalizing");
          setStatus("Transcribing...");
          break;
        case "session_finished": {
          const { id, status, content } = msg.session;
          const transcriptId = String(id ?? msgSessionId ?? activeSessionId ?? "");
          previewRef.current = { sessionId: msgSessionId ?? activeSessionId, transcriptId, closed: true };
          updateLevel(0);
          setRecordingState("idle");
          setStatus("Stopped");
          applyInputWarning("", "", []);
          const failed = status === "failed";
          if (typeof content === "string" && !isFailureOnlyContent(status, content) && (!failed || content.trim())) {
            setLastTranscriptId(failed ? "" : transcriptId);
            setFinalText(content);
            setInterimText("");
          }
          onSessionFinished();
          break;
        }
        case "error":
          showRecordingErrorToast(toast, msg);
          if (!msgSessionId && activeSessionId) {
            // Sessionless errors are rejected starts; the displayed session,
            // for example a transcript still finalizing, is unaffected.
            break;
          }
          updateLevel(0);
          setRecordingState("idle");
          setStatus("Stopped");
          applyInputWarning("", "", []);
          break;
        case "settings_updated":
          void queryClient.invalidateQueries({ queryKey: ["/api/settings"], exact: true });
          break;
        default:
          break;
      }
    },
    [applyBackendStateSnapshot, applyInputWarning, beginPreview, updateLevel, onSessionFinished, queryClient],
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

  const handleToggle = () => {
    const action = isMicCaptureActive || micStartPending ? "stop" : "start";
    if (action === "start") {
      recordingStartedAtMsRef.current = Date.now();
      setElapsed(0);
    }
    void run(action, true);
  };

  const clock = formatTime(elapsed);
  const canStop = isMicCaptureActive || micStartPending;
  const meetingInUse = !canStop && !toggleAction && meeting;
  const controlDisabled = toggleAction !== null || (!isConnected && !canStop);
  const controlBusy = toggleAction !== null || micStartPending || isPreparing;

  function recordingPrompt() {
    if (toggleAction === "start")
      return {
        status: t("Starting"),
        action: t("Starting recording"),
        hint: t("Connecting to your input device"),
      };
    if (toggleAction === "stop")
      return {
        status: t("Stopping"),
        action: t("Stopping recording"),
        hint: t("Saving your recording"),
      };
    if (nativeCleanupPending)
      return {
        status: t("Stopping"),
        action: t("Stop recording"),
        hint: t("Use the microphone button to stop"),
      };
    if (micStartPending)
      return {
        status: t("Preparing next recording"),
        action: t("Cancel next recording"),
        hint: t("Starts as soon as the microphone is ready"),
      };
    if (isRecording) return { status: t("Listening"), action: t("Stop recording") };
    if (isPreparing)
      return {
        status: t("Preparing microphone"),
        action: t("Stop recording"),
        hint: t("Connecting to your input device"),
      };
    if (meetingInUse)
      return {
        status: t("Active meeting"),
        action: t("Open meeting"),
        hint: t("Dictation is available after the meeting."),
      };
    if (isTranscribing)
      return {
        status: t("Transcribing"),
        action: t("Start next recording"),
        hint: t("You can start your next recording now"),
      };
    if (!isConnected) return { status: t("Offline"), action: t("Start recording"), hint: t("Reconnecting to Scriber") };

    const keys = hotkeyKeyLabels(settings?.hotkey || settings?.hotkeyRaw, t);
    return {
      status: t("Ready"),
      action: t("Start recording"),
      hint: keys.length > 0 && (
        <span data-testid="live-mic-hotkey-hint">
          {settings?.mode === "push_to_talk" ? (
            <HotkeySentence template={t("Hold {{hotkey}}")} keys={keys} />
          ) : (
            <HotkeyKeycaps keys={keys} />
          )}
        </span>
      ),
    };
  }

  const prompt = recordingPrompt();
  const phase = isRecording
    ? "recording"
    : controlBusy || isTranscribing
      ? "pending"
      : isConnected
        ? "ready"
        : "offline";
  const placeholder = hasActiveSession
    ? localizedLiveStatus(status, isTranscribing ? "Transcribing..." : "Listening", t)
    : t("Your transcript will appear here.");

  return (
    <>
      <RecordingHeader active={canStop} queued={micStartPending} control={toggleRef} elapsed={clock} />
      <section className="recorder" data-phase={phase} aria-label={t("Live transcription")}>
        <div className="recorder-console">
          <div className="recorder-readout">
            <span className="recorder-status">{prompt.status}</span>
            {!meetingInUse && (
              <span role="timer" className="recorder-clock">
                {clock}
              </span>
            )}
          </div>
          <div className="recorder-switch">
            <SoundRibbon />
            {meetingInUse ? (
              <Link href={meetingInUse.path} className="recorder-trigger">
                <span className="recorder-disc">
                  <CalendarClock className="size-9" aria-hidden="true" />
                </span>
                <span>{prompt.action}</span>
              </Link>
            ) : (
              <button
                ref={toggleRef}
                type="button"
                id="live-mic-toggle-button"
                className="recorder-trigger"
                onClick={handleToggle}
                disabled={controlDisabled}
                aria-busy={controlBusy}
                aria-label={prompt.action}
                data-stop={canStop}
              >
                <span className="recorder-disc">
                  <span className="recorder-halo" ref={haloRef} />
                  {canStop ? (
                    <Square className="size-7 fill-current" aria-hidden="true" />
                  ) : (
                    <Mic className="size-9" aria-hidden="true" />
                  )}
                </span>
                <span>{prompt.action}</span>
              </button>
            )}
          </div>
          <div className="recorder-hint">
            {isRecording ? (
              <canvas
                ref={canvasRef}
                className="h-8 w-full max-w-[224px]"
                aria-label={t("Recording audio level")}
                role="img"
              />
            ) : (
              prompt.hint
            )}
          </div>
        </div>

        <div className="recorder-document">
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
          <LiveTranscript
            recording={isRecording}
            active={hasActiveSession}
            text={finalText}
            interim={interimText}
            placeholder={placeholder}
            lastId={lastTranscriptId}
          />

          {isRecording && inputWarning && (
            <div
              className="mt-3 space-y-3 rounded-xl border border-warning/35 bg-warning/10 px-4 py-3 text-sm text-warning"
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
                      className="h-8 bg-warning/10 text-warning hover:bg-warning/20"
                      onClick={() => handleInputWarningAction(action)}
                    >
                      {t(action.label)}
                    </Button>
                  ))}
                </div>
              )}
            </div>
          )}
          {!hasActiveSession && <RecordingPreferences settings={settings} />}
        </div>
      </section>
    </>
  );
});

export default function LiveMic() {
  const filters = useTranscriptHistoryPanelState({ defaultViewMode: "grid" });
  const { debouncedSearch, viewMode } = filters;
  const { cardProps, refreshHistory } = useTranscriptHistoryActions("mic", viewMode);
  const transcriptsQuery = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type: "mic", q: debouncedSearch });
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
      <LiveMicStage onSessionFinished={refreshHistory} />

      <section className="live-mic-history mt-7 space-y-3 pb-2">
        <TranscriptHistoryPanel
          source="mic"
          filters={filters}
          query={transcriptsQuery}
          getItemGroup={getTranscriptHistoryGroup}
          renderItem={renderHistoryItem}
        />
      </section>
    </div>
  );
}
