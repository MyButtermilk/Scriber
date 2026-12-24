import { useEffect, useState, useCallback, memo, useMemo, useRef } from "react";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { useIsRouteActive } from "@/contexts/RouteActiveContext";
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
import { TranscriptHistoryPanel } from "@/components/transcript-history-panel";
import { useQueryClient } from "@tanstack/react-query";
import type { BackendStateResponse, TranscriptHistoryItem } from "@/lib/api-types";
import { useI18n } from "@/i18n";
import { apiUrl } from "@/lib/backend";
import { fetchWithTimeout } from "@/lib/fetch-with-timeout";
import { toast } from "@/hooks/use-toast";
import { onTranscriptDeleted } from "@/lib/transcript-cache";
import { createLiveTranscript } from "@/components/live-mic/live-transcript-store";
import { showRecordingErrorToast } from "@/lib/recording-error-toast";
import {
  dictationHelp,
  dictationNotice,
  dictationTranscriptHelp,
  isLocalSpeechModel,
  type DictationHelp,
} from "@/lib/dictation-help";
import { isFailureOnlyContent } from "@/lib/request-errors";
import { useOfflineHint } from "@/hooks/use-offline-hint";
import { useTranscriptHistoryPanelState } from "@/hooks/use-transcript-history-panel-state";
import { formatDurationLikeYoutube } from "@/lib/duration";
import {
  serviceToTranscriptionModel,
  spokenLanguageOption,
  TRANSCRIPTION_MODEL_OPTIONS,
} from "@/lib/transcription-options";
import { useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import { createTranscriptHistoryGrouper } from "@/lib/transcript-history-period";
import { useLiveMicCommand } from "@/contexts/LiveMicContext";
import { createLiveMicSnapshotFence } from "@/lib/runtime-message-state";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { liveSign } from "@/signs/catalog";
import { createSoundSource } from "@/signs/level";
import type { SoundSignHandle } from "@/signs/SoundSign";
import { Stage } from "@/signs/Stage";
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

// Status can also carry provider diagnostics. Keep those out of the text pane.
function liveStatus(value: unknown): string {
  switch (value) {
    case "Listening":
    case "Preparing microphone...":
    case "Transcribing...":
    case "Finalizing your transcript":
    case "Stopping recording":
      return value;
    default:
      return "";
  }
}

function localizedTranscriptLanguage(value: string | null | undefined, t: ReturnType<typeof useI18n>["t"]): string {
  const source = String(value || "").trim();
  if (!source) return t("Unknown language");
  return t(spokenLanguageOption(source)?.label || source);
}

// Memoized TranscriptCard to prevent unnecessary re-renders
const TranscriptCard = memo(function TranscriptCard(props: TranscriptHistoryCardProps) {
  const { item } = props;
  const { t } = useI18n();
  const languageLabel = localizedTranscriptLanguage(item.language, t);
  const failed = item.status === "failed";
  const issue = failed ? dictationTranscriptHelp(item) : null;
  const preview = item.preview?.trim();
  const hasPreview = preview && preview !== item.title && !isFailureOnlyContent(item.status, preview, item.mediaError);
  const fallback = issue
    ? t(issue.title)
    : item.status === "processing" || item.status === "recording"
      ? t(liveStatus(item.step) || "Transcription in progress")
      : item.title.trim() || t("No transcript preview available");
  const actionItem = isFailureOnlyContent(item.status, item.title, item.mediaError)
    ? { ...item, title: fallback }
    : item;
  const description = issue && (hasPreview ? [t(issue.title), t(issue.guidance)].join(". ") : t(issue.guidance));

  return (
    <TranscriptHistoryCard {...props} className="live-recording-card">
      <div className="history-date">
        <AudioLines className="size-4 shrink-0 text-primary" aria-hidden="true" />
        <TranscriptHistoryDate item={item} className="live-recording-date tabular-nums" />
        {failed && <span className="history-failed">{t("Failed")}</span>}
      </div>
      <h3 className="history-title">
        <button type="button" title={description || undefined} aria-description={description || undefined}>
          {hasPreview ? preview : fallback}
        </button>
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
      <TranscriptHistoryActions {...props} item={actionItem} />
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
  const offline = useOfflineHint();
  const model = settings?.defaultSttService;
  const currentModel = useRef(model);
  useEffect(() => {
    currentModel.current = model;
  }, [model]);
  const [failure, setFailure] = useState<DictationHelp | null>(null);
  const meeting = useActiveMeeting();
  const [recordingState, setRecordingState] = useState<LiveRecordingState>("idle");
  const isRecording = recordingState === "recording";
  const [micStartPending, setMicStartPending] = useState(false);
  const [nativeCleanupPending, setNativeCleanupPending] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  const [status, setStatus] = useState<string>("Stopped");
  const [inputWarning, setInputWarning] = useState("");
  const [inputWarningActions, setInputWarningActions] = useState<InputWarningAction[]>([]);
  const [stream] = useState(createLiveTranscript);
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
  // Samples go straight to the drawing. They never render the transcript.
  const [voice] = useState(() => createSoundSource());
  const updateLevel = useCallback((rms: number) => voice.setRms(rms > 1 ? rms / 100 : rms), [voice]);
  const signRef = useRef<SoundSignHandle>(null);
  const wasRecording = useRef(false);
  useEffect(() => {
    if (isRecording !== wasRecording.current) signRef.current?.burst(isRecording ? 9 : 5);
    wasRecording.current = isRecording;
  }, [isRecording]);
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
    setFailure(null);
    recordingStartedAtMsRef.current = null;
    setElapsed(0);
  }, []);
  const finishFailedPreview = useCallback(
    (issue: DictationHelp, content?: string) => {
      stream.finish("", content, "failed");
      // The status, typed error and final record can arrive separately.
      // A generic status must never replace a more specific diagnosis.
      setFailure((previous) => (previous && previous.kind !== "failed" ? previous : issue));
    },
    [stream],
  );
  useEffect(
    () =>
      onTranscriptDeleted(queryClient, (id) => {
        if (previewRef.current.transcriptId !== id) return;
        previewRef.current.closed = true;
        setFailure(null);
        stream.clear();
      }),
    [queryClient, stream],
  );
  const pendingSnapshotRef = useRef<ReturnType<typeof createLiveMicSnapshotFence> | null>(null);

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
    if (typeof message !== "string" || !message.trim()) {
      setInputWarning("");
      setInputWarningActions([]);
      return;
    }
    const low = code === "mic_level_very_low" || /very low|niedriger eingangspegel/i.test(message);
    setInputWarning(low ? "Microphone input level is very low." : dictationNotice("audio").guidance);
    // Use only known destinations and translate our own labels. Older servers
    // supply German action labels even when the app language is English.
    const known = INPUT_WARNING_ACTIONS_BY_CODE.mic_level_very_low;
    const selected = Array.isArray(actions)
      ? known.filter((action) => actions.some((entry) => entry?.id === action.id))
      : [];
    setInputWarningActions(selected.length ? selected : low ? known : []);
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
      setStatus(liveStatus(state.status));
      applyInputWarning(state.inputWarning, state.inputWarningCode, state.inputWarningActions);
      if (previewRef.current.closed) return;
      if (nextState === "failed" || state.current?.status === "failed") {
        if (newSession) stream.clear();
        const issue = dictationTranscriptHelp(state.current ?? {}, {
          model: currentModel.current,
          offline: navigator.onLine === false,
        });
        finishFailedPreview(issue, preserveFinalText ? undefined : state.current?.content);
      } else if (typeof state.current?.content === "string" || newSession) {
        stream.restore(state.current?.content ?? "", { preserveFinalText, preserveInterimText });
      }
    },
    [applyInputWarning, beginPreview, finishFailedPreview, stream, updateLevel],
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
      } catch {
        toast({
          title: t("Could not open settings"),
          description: t("Please open Windows Sound settings manually."),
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
        stream.clear();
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
            if (nextState === "failed" && !preview.closed) finishFailedPreview(dictationNotice("failed"));
            if (nextState !== "recording") {
              updateLevel(0);
            }
          }
          setStatus(liveStatus(msg.status));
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
          stream.receive(msg);
          break;
        case "session_started":
          beginPreview(msgSessionId);
          updateLevel(0);
          setMicStartPending(false);
          setRecordingState("initializing");
          setStatus("Preparing microphone...");
          applyInputWarning("", "", []);
          stream.clear();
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
          if (status === "failed") {
            const issue = dictationTranscriptHelp(msg.session, { model, offline: navigator.onLine === false });
            finishFailedPreview(issue, content);
          } else {
            stream.finish(transcriptId, content, status);
            setFailure(null);
          }
          onSessionFinished();
          break;
        }
        case "error":
          if (msgSessionId && preview.closed && stream.getSnapshot().outcome !== "failed") break;
          showRecordingErrorToast(toast, msg);
          if (!msgSessionId && activeSessionId) {
            // Sessionless errors are rejected starts; the displayed session,
            // for example a transcript still finalizing, is unaffected.
            break;
          }
          setFailure(dictationHelp({ ...msg, model, offline: navigator.onLine === false }));
          if (msgSessionId && !preview.closed) stream.finish("", undefined, "failed");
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
    [
      applyBackendStateSnapshot,
      applyInputWarning,
      beginPreview,
      finishFailedPreview,
      stream,
      updateLevel,
      onSessionFinished,
      queryClient,
      model,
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
        applyBackendStateSnapshot(state, snapshotFence.newerText(state.sessionId));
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
  const meetingInUse = !canStop && !toggleAction && meeting?.usesMicrophone && meeting;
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
    const keys = hotkeyKeyLabels(settings?.hotkey || settings?.hotkeyRaw, t);
    if (isRecording)
      return {
        status: t("Listening"),
        action: t("Stop recording"),
        hint: keys.length > 0 && (
          <span className="recorder-shortcut">
            <span>
              {settings?.mode === "push_to_talk" ? t("Release in the target window") : t("Stop in the target window")}
            </span>
            <HotkeyKeycaps keys={keys} />
          </span>
        ),
      };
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
    if (!isConnected)
      return {
        status: t("Reconnecting to Scriber"),
        action: t(isTranscribing ? "Start next recording" : "Start recording"),
      };
    if (isTranscribing)
      return {
        status: t("Transcribing"),
        action: t("Start next recording"),
        hint: t("You can start your next recording now"),
      };

    return {
      status: t("Ready"),
      action: t("Start recording"),
      hint: keys.length > 0 && (
        <span className="recorder-shortcut">
          <span>{t("Keyboard shortcut")}</span>
          <span data-testid="live-mic-hotkey-hint">
            {settings?.mode === "push_to_talk" ? (
              <HotkeySentence template={t("Hold {{hotkey}}")} keys={keys} />
            ) : (
              <HotkeyKeycaps keys={keys} />
            )}
          </span>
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
    ? t(
        liveStatus(status) ||
          (isTranscribing ? "Transcribing..." : isPreparing ? "Preparing microphone..." : "Listening"),
      )
    : t("Your transcript will appear here.");

  function currentNotice(): DictationHelp | null {
    if (nativeCleanupPending) return dictationNotice("stopping");
    if (!isConnected && !meetingInUse) return dictationNotice(isMicCaptureActive ? "active" : "service");
    if (failure) return failure.kind === "offline" && !offline ? dictationNotice("backOnline") : failure;
    if (!offline || !model || isLocalSpeechModel(model) || hasActiveSession || meetingInUse) return null;
    const selected = serviceToTranscriptionModel(model, settings?.sonioxMode || "realtime");
    return TRANSCRIPTION_MODEL_OPTIONS.some((option) => option.value === selected) ? dictationNotice("offline") : null;
  }
  const notice = currentNotice();

  return (
    <>
      <RecordingHeader active={canStop} queued={micStartPending} control={toggleRef} elapsed={clock} />
      <Stage
        className="recorder"
        data-phase={phase}
        aria-label={t("Live transcription")}
        sign={liveSign}
        signRef={signRef}
        signLabel={isRecording ? t("Recording audio level") : undefined}
        voice={voice}
        listening={isRecording}
        panel={
          <div className="recorder-console">
            <div className="recorder-readout">
              <span className="recorder-status">{prompt.status}</span>
              {!meetingInUse && (
                <span role="timer" className="recorder-clock">
                  {clock}
                </span>
              )}
            </div>
            {meetingInUse ? (
              <Link href={meetingInUse.path} className="recorder-trigger">
                <span className="recorder-disc">
                  <CalendarClock aria-hidden="true" />
                </span>
                <span className="recorder-action">{prompt.action}</span>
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
                aria-describedby={phase === "ready" ? "dictation-insertion-tip" : undefined}
                data-stop={canStop}
              >
                <span className="recorder-disc">
                  <Mic aria-hidden="true" />
                  <Square aria-hidden="true" />
                </span>
                <span className="recorder-action">{prompt.action}</span>
              </button>
            )}
            {phase === "ready" && (
              <span id="dictation-insertion-tip" className="sr-only">
                {t(
                  "To insert the text, place the cursor in the destination field and stop dictation with the shortcut.",
                )}
              </span>
            )}
            <div className="recorder-hint">{prompt.hint}</div>
          </div>
        }
      >
        <div className="recorder-document">
          <p className="sr-only" role="status" aria-live="polite" aria-atomic="true">
            {nativeCleanupPending
              ? t("Microphone stop not confirmed")
              : micStartPending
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
            stream={stream}
            placeholder={placeholder}
            notice={notice}
            onDismiss={
              failure && (notice === failure || notice?.kind === "backOnline") ? () => setFailure(null) : undefined
            }
          />

          {isConnected && isRecording && inputWarning && (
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
      </Stage>
    </>
  );
});

export default function LiveMic() {
  const active = useIsRouteActive();
  const { t } = useI18n();
  const filters = useTranscriptHistoryPanelState({ defaultViewMode: "grid" });
  const { debouncedSearch, viewMode } = filters;
  const { cardProps, refreshHistory } = useTranscriptHistoryActions("mic", viewMode);
  const transcriptsQuery = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type: "mic", q: debouncedSearch });
  const historyLocalDay = new Date().setHours(0, 0, 0, 0);
  const getTranscriptHistoryGroup = useMemo(
    () => createTranscriptHistoryGrouper(new Date(historyLocalDay), t),
    [historyLocalDay, t],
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
      {/* Only the history survives navigation. Rehydrate the current session on return. */}
      {active && <LiveMicStage onSessionFinished={refreshHistory} />}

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
