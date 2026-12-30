import { useEffect, useState, useCallback, memo, useMemo, useRef } from "react";
import { useSharedWebSocket, type ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { useIsRouteActive } from "@/contexts/RouteActiveContext";
import { Link } from "wouter";
import { CalendarClock, KeyRound, Mic, Square } from "lucide-react";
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
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";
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
import { useLiveMicCommand, useMicActivity, useMicCaptureId } from "@/contexts/LiveMicContext";
import { createLiveMicSnapshotFence, isLiveMicCaptureStatus, liveMicSessionId } from "@/lib/runtime-message-state";
import { useRecordingSettings } from "@/hooks/use-recording-settings";
import { recordingSettingPath, SETTINGS_SECTION_IDS } from "@/lib/settings-presentation";
import { missingSpeechProvider } from "@/lib/transcription-credentials";
import { liveSign } from "@/signs/catalog";
import { createSoundSource } from "@/signs/level";
import type { SoundSignHandle } from "@/signs/SoundSign";
import { Stage } from "@/signs/Stage";
import { HotkeyKeycaps, HotkeySentence } from "@/components/hotkey-keycaps";
import { hotkeyKeyLabels } from "@/lib/hotkey-labels";

type LiveRecordingState = "idle" | "initializing" | "recording" | "finalizing" | "completed" | "failed";
type WebSocketStateMessage = Extract<ScriberWebSocketMessage, { type: "state" }>;
type BackendLiveStateSnapshot = BackendStateResponse | WebSocketStateMessage;
type SnapshotFence = ReturnType<typeof createLiveMicSnapshotFence>;
type PreviewPhase = "open" | "finalizing" | "idle" | "closed";

function acceptsWords(phase: PreviewPhase) {
  return phase === "open" || phase === "finalizing";
}

function matchingRecording(state: BackendLiveStateSnapshot) {
  const recordId = state.current?.id;
  return state.sessionId && recordId != null && String(recordId) !== state.sessionId
    ? { ...state, current: null }
    : state;
}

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

/** A recording names its language only where it differs from the interface. */
function foreignLanguage(value: string | null | undefined, { t, locale }: ReturnType<typeof useI18n>): string {
  const source = String(value || "").trim();
  const option = spokenLanguageOption(source);
  if (!source || option?.value === "auto" || option?.value === locale) return "";
  return t(option?.label || source);
}

// Memoized TranscriptCard to prevent unnecessary re-renders
const TranscriptCard = memo(function TranscriptCard(props: TranscriptHistoryCardProps) {
  const { item } = props;
  const i18n = useI18n();
  const { t } = i18n;
  const language = foreignLanguage(item.language, i18n);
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
      <h3 className="history-title">
        <button type="button" title={description || undefined} aria-description={description || undefined}>
          {hasPreview ? preview : fallback}
        </button>
      </h3>
      <div className="history-meta">
        {failed && <span className="history-failed">{t("Failed")}</span>}
        <TranscriptHistoryDate item={item} className="live-recording-date tabular-nums" />
        <span className="tabular-nums">{formatDurationLikeYoutube(item.duration)}</span>
        {language && (
          <span className="truncate" title={language}>
            {language}
          </span>
        )}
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

function RecordingAnnouncement({ message }: { message?: string }) {
  const { t } = useI18n();
  const [wasActive, setWasActive] = useState(false);
  useEffect(() => {
    if (message) setWasActive(true);
  }, [message]);
  return (
    <p className="sr-only" role="status" aria-live="polite" aria-atomic="true">
      {message ?? (wasActive ? t("Recording stopped.") : "")}
    </p>
  );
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
  // The shared controls already know about a hotkey press on another page.
  // Keep Stop available and ignore earlier finalizers during navigation.
  const activity = useMicActivity();
  const captureId = useMicCaptureId();
  const [recordingState, setRecordingState] = useState<LiveRecordingState>(
    activity === "recording" ? "recording" : activity === "preparing" ? "initializing" : "idle",
  );
  const isRecording = recordingState === "recording";
  const [micStartPending, setMicStartPending] = useState(activity === "queued");
  const [nativeCleanupPending, setNativeCleanupPending] = useState(activity === "cleanup");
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
  const wasRecording = useRef(isRecording);
  useEffect(() => {
    if (isRecording !== wasRecording.current) signRef.current?.burst(isRecording ? 9 : 5);
    wasRecording.current = isRecording;
  }, [isRecording]);
  const isPreparing = recordingState === "initializing";
  const isTranscribing = recordingState === "finalizing";
  // Several socket events can arrive before React commits the next render.
  // Decide which session owns the preview synchronously, in delivery order.
  const previewRef = useRef<{ sessionId: string | null; transcriptId: string; phase: PreviewPhase }>({
    sessionId: captureId,
    transcriptId: captureId ?? "",
    phase: "open",
  });
  const beginPreview = useCallback((sessionId: string | null) => {
    previewRef.current = { sessionId, transcriptId: sessionId ?? "", phase: "open" };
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
  const pendingSnapshotRef = useRef<SnapshotFence | null>(null);
  useEffect(
    () =>
      onTranscriptDeleted(queryClient, (id) => {
        const buffered = pendingSnapshotRef.current?.forget(id);
        if (buffered && !previewRef.current.sessionId) {
          previewRef.current = { sessionId: id, transcriptId: id, phase: "closed" };
        }
        if (previewRef.current.transcriptId !== id) return;
        previewRef.current.phase = "closed";
        setFailure(null);
        stream.clear();
      }),
    [queryClient, stream],
  );
  const syncElapsed = useCallback((current?: BackendLiveStateSnapshot["current"]) => {
    if (current) {
      const startedAt = Date.parse(String(current.processingStartedAt || current.createdAt || ""));
      if (Number.isFinite(startedAt)) recordingStartedAtMsRef.current = startedAt;
    }
    const now = Date.now();
    recordingStartedAtMsRef.current ??= now;
    setElapsed(Math.max(0, Math.floor((now - recordingStartedAtMsRef.current) / 1000)));
  }, []);

  useEffect(() => {
    if (!isRecording) return;
    syncElapsed();
    const interval = window.setInterval(syncElapsed, 500);
    return () => window.clearInterval(interval);
  }, [isRecording, syncElapsed]);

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
    (state: BackendLiveStateSnapshot, fence?: SnapshotFence | null) => {
      const sessionId = liveMicSessionId(state);
      const nextState = coerceRecordingState(state.recordingState, state.listening ? "recording" : "idle");
      const active = nextState === "recording" || nextState === "initializing";
      const preview = previewRef.current;
      // Recording IDs are never reused. A delayed snapshot cannot reopen a
      // retired recording. An anonymous legacy capture can still start afresh.
      if (active && sessionId && sessionId === preview.sessionId && preview.phase !== "open") return;
      const newSession = sessionId ? sessionId !== preview.sessionId : active && preview.phase !== "open";
      if (newSession) beginPreview(sessionId);

      setMicStartPending(state.micStartPending === true);
      setNativeCleanupPending(state.nativeCleanupPending === true);
      setRecordingState(nextState);
      if (nextState === "recording") syncElapsed(state.current);
      else updateLevel(0);
      setStatus(liveStatus(state.status));
      if (!fence?.hasNewerWarning(sessionId)) {
        applyInputWarning(state.inputWarning, state.inputWarningCode, state.inputWarningActions);
      }
      if (previewRef.current.phase === "closed") return;
      if (nextState === "finalizing") previewRef.current.phase = "finalizing";
      const pending = fence?.wordsFor(sessionId);
      if (!state.current && !state.listening && (nextState === "idle" || nextState === "completed")) {
        if (newSession) stream.restore("", { newSession, pending });
        previewRef.current.phase = "idle";
        stream.retire();
        return;
      }
      const failed = nextState === "failed" || state.current?.status === "failed";
      const content = state.current?.content;
      if (newSession || pending?.length || (!failed && typeof content === "string")) {
        stream.restore(failed && isFailureOnlyContent("failed", content) ? "" : (content ?? ""), {
          finalSequence: state.current?.finalSequence,
          pending,
          newSession,
        });
      }
      if (failed) {
        previewRef.current.phase = "idle";
        const issue = dictationTranscriptHelp(state.current ?? {}, {
          model: currentModel.current,
          offline: navigator.onLine === false,
        });
        finishFailedPreview(issue, pending?.length ? undefined : content);
      }
    },
    [applyInputWarning, beginPreview, finishFailedPreview, stream, syncElapsed, updateLevel],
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
      const msgSessionId = liveMicSessionId(msg);
      const preview = previewRef.current;
      if (msg.type === "session_started" && msgSessionId && msgSessionId === preview.sessionId) return;
      const activeSessionId = acceptsWords(preview.phase) ? preview.sessionId : null;
      const differentSession = msgSessionId && preview.sessionId && msgSessionId !== preview.sessionId;
      const fence = pendingSnapshotRef.current;
      if (msg.type === "transcript") {
        // A previous finalizer can finish first. Keep each recording's words
        // separate until the initial state identifies the current capture.
        fence?.observe(msg);
        if (!acceptsWords(preview.phase) || differentSession) return;
        if (!preview.sessionId && msgSessionId) {
          if (fence) return;
          beginPreview(msgSessionId);
          stream.clear();
        }
        stream.receive(msg);
        return;
      }
      if (
        (!activeSessionId || preview.phase === "finalizing") &&
        (preview.sessionId !== msgSessionId || (!msgSessionId && preview.phase !== "open")) &&
        ((msg.type === "status" && isLiveMicCaptureStatus(msg)) ||
          (msg.type === "audio_level" && msgSessionId && fence?.recognizeMeter(msgSessionId)))
      ) {
        // Only a live producer emits meter samples. A matching sample and
        // transcript can identify it while an earlier finalizer is finishing.
        beginPreview(msgSessionId);
        stream.restore("", { newSession: true, pending: fence?.wordsFor(msgSessionId) });
        if (msg.type === "audio_level") setRecordingState("recording");
      } else if (msg.type !== "state" && msg.type !== "session_started" && msg.type !== "settings_updated") {
        if (differentSession) return;
        if (preview.phase === "closed" && msg.type === "session_finished") return;
        if (!acceptsWords(preview.phase) && (msg.type === "transcribing" || msg.type === "audio_level")) return;
        if (
          !preview.sessionId &&
          msgSessionId &&
          (msg.type === "session_finished" ||
            msg.type === "transcribing" ||
            msg.type === "error" ||
            (msg.type === "status" && msg.recordingState === "failed"))
        ) {
          // A stop or failure can be the first event to identify a partial transcript.
          beginPreview(msgSessionId);
          const pending = fence?.wordsFor(msgSessionId);
          if (pending?.length) stream.restore("", { newSession: true, pending });
        }
      }
      fence?.observe(msg);

      switch (msg.type) {
        case "state":
          applyBackendStateSnapshot(matchingRecording(msg), fence);
          fence?.release();
          pendingSnapshotRef.current = null;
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
            if (!acceptsWords(previewRef.current.phase) && nextState !== "failed") return;
            if (previewRef.current.phase === "finalizing" && isLiveMicCaptureStatus(msg)) return;
            setRecordingState(nextState);
            if (nextState === "finalizing") previewRef.current.phase = "finalizing";
            if (nextState === "failed" && previewRef.current.phase !== "closed") {
              previewRef.current.phase = "idle";
              finishFailedPreview(dictationNotice("failed"));
            } else if (msg.recordingState === "idle" || msg.recordingState === "completed") {
              previewRef.current.phase = "idle";
              stream.retire();
            }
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
        case "session_started": {
          const pending = fence?.wordsFor(msgSessionId, { newStart: true });
          fence?.release();
          pendingSnapshotRef.current = null;
          beginPreview(msgSessionId);
          updateLevel(0);
          setMicStartPending(false);
          setRecordingState("initializing");
          setStatus("Preparing microphone...");
          applyInputWarning("", "", []);
          stream.restore("", { newSession: true, pending });
          break;
        }
        case "transcribing":
          previewRef.current.phase = "finalizing";
          updateLevel(0);
          setRecordingState("finalizing");
          setStatus("Transcribing...");
          break;
        case "session_finished": {
          const { id, status, content } = msg.session;
          const transcriptId = String(id ?? msgSessionId ?? preview.sessionId ?? "");
          previewRef.current = { sessionId: msgSessionId ?? preview.sessionId, transcriptId, phase: "closed" };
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
          if (msgSessionId && preview.phase === "closed" && stream.getSnapshot().outcome !== "failed") break;
          showRecordingErrorToast(toast, msg);
          if (!msgSessionId && (activeSessionId || isMicCaptureActive || micStartPending)) {
            // Sessionless errors are rejected starts; the displayed session,
            // for example a transcript still finalizing, is unaffected.
            break;
          }
          setFailure(dictationHelp({ ...msg, model, offline: navigator.onLine === false }));
          if (msgSessionId && previewRef.current.phase !== "closed") {
            previewRef.current.phase = "idle";
            stream.finish("", undefined, "failed");
          }
          updateLevel(0);
          setRecordingState("idle");
          setStatus("Stopped");
          applyInputWarning("", "", []);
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
      isMicCaptureActive,
      micStartPending,
      stream,
      updateLevel,
      onSessionFinished,
      model,
    ],
  );

  // PERFORMANCE: Uses singleton WebSocket connection (shared across all pages)
  const { isConnected } = useSharedWebSocket(handleWsMessage, "audio_level");

  const readSnapshot = useCallback(
    async (fence: SnapshotFence) => {
      const response = await fetchJsonWithTimeout<BackendStateResponse>(
        apiUrl("/api/state"),
        { credentials: "include", signal: fence.signal },
        5_000,
      );
      if (fence.signal.aborted || pendingSnapshotRef.current !== fence) return;
      const state = matchingRecording(response);
      const sessionId = liveMicSessionId(state);
      if (fence.acceptsSnapshot(state)) {
        applyBackendStateSnapshot(state, fence);
      } else if (
        sessionId === previewRef.current.sessionId &&
        state.recordingState === "recording" &&
        state.current?.status !== "failed" &&
        typeof state.current?.content === "string"
      ) {
        if (previewRef.current.phase === "open" && fence.acceptsPrefix(sessionId)) {
          syncElapsed(state.current);
          stream.restore(state.current.content, {
            finalSequence: state.current.finalSequence,
            pending: fence.wordsFor(sessionId),
          });
        } else if (sessionId) {
          stream.recoverPrefix(state.current.content, state.current.finalSequence, fence.wordsFor(sessionId));
        }
      }
    },
    [applyBackendStateSnapshot, stream, syncElapsed],
  );

  useEffect(() => {
    // Route navigation does not reconnect the shared socket. A failed
    // initial read gets one retry, retaining only this page's pending words.
    const fence = createLiveMicSnapshotFence();
    pendingSnapshotRef.current = fence;
    let retry: number | undefined;
    const hydrate = async () => {
      if (fence.signal.aborted) return;
      if (retry !== undefined) fence.beginRetry();
      try {
        await readSnapshot(fence);
      } catch {
        if (!fence.signal.aborted && retry === undefined) {
          retry = window.setTimeout(hydrate, 750);
          return;
        }
      }
      fence.release();
      if (pendingSnapshotRef.current === fence) pendingSnapshotRef.current = null;
    };
    void hydrate();
    return () => {
      window.clearTimeout(retry);
      fence.cancel();
      if (pendingSnapshotRef.current === fence) pendingSnapshotRef.current = null;
    };
  }, [readSnapshot]);

  useEffect(() => {
    // The shared WebSocket sends an authoritative state snapshot on connect
    // and all subsequent live state transitions. Poll only while an active
    // session has lost that connection; otherwise this endpoint repeatedly
    // serializes and parses the complete, growing transcript for no benefit.
    if (!hasActiveSession || isConnected) {
      return;
    }

    let inFlight: SnapshotFence | null = null;
    const reconcileBackendState = async () => {
      if (pendingSnapshotRef.current) return;
      const fence = createLiveMicSnapshotFence();
      pendingSnapshotRef.current = fence;
      inFlight = fence;
      try {
        await readSnapshot(fence);
      } catch {
        // WebSocket remains authoritative; this repairs missed terminal states and reconnect gaps.
      } finally {
        if (pendingSnapshotRef.current === fence) pendingSnapshotRef.current = null;
        if (inFlight === fence) inFlight = null;
      }
    };

    const firstCheck = window.setTimeout(reconcileBackendState, 750);
    const interval = window.setInterval(reconcileBackendState, 2000);
    return () => {
      inFlight?.cancel();
      if (pendingSnapshotRef.current === inFlight) pendingSnapshotRef.current = null;
      window.clearTimeout(firstCheck);
      window.clearInterval(interval);
    };
  }, [readSnapshot, hasActiveSession, isConnected]);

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
  const setupProvider =
    isConnected && !canStop && !meetingInUse && !toggleAction ? missingSpeechProvider(settings) : undefined;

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
    if (setupProvider)
      return {
        status: isTranscribing ? t("Transcribing") : t("Setup required"),
        action: t("Set up {{provider}}", { provider: setupProvider }),
        hint: (
          <Link className="underline underline-offset-4" href={recordingSettingPath("setting-onnx")}>
            {t("Choose a local model instead")}
          </Link>
        ),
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
      : setupProvider
        ? "setup"
        : isConnected
          ? "ready"
          : "offline";
  const placeholder = hasActiveSession
    ? t(
        liveStatus(status) ||
          (isTranscribing ? "Transcribing..." : isPreparing ? "Preparing microphone..." : "Listening"),
      )
    : setupProvider
      ? t("Add your {{provider}} credentials to start dictating.", { provider: setupProvider })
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
              {!meetingInUse && (!setupProvider || isTranscribing) && (
                <span role="timer" className="recorder-clock">
                  {clock}
                </span>
              )}
            </div>
            {meetingInUse || setupProvider ? (
              <Link
                href={meetingInUse ? meetingInUse.path : `/settings#${SETTINGS_SECTION_IDS.apiKeys}`}
                className="recorder-trigger"
              >
                <span className="recorder-disc">
                  {meetingInUse ? <CalendarClock aria-hidden="true" /> : <KeyRound aria-hidden="true" />}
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
          <RecordingAnnouncement
            message={
              nativeCleanupPending
                ? t("Microphone stop not confirmed")
                : micStartPending
                  ? t("Next recording queued. Starts as soon as the microphone is ready.")
                  : isRecording
                    ? t("Recording started.")
                    : isPreparing
                      ? t("Preparing microphone.")
                      : isTranscribing
                        ? t("Transcribing recording.")
                        : undefined
            }
          />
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
