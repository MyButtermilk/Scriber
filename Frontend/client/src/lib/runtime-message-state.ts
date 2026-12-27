import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import type { BackendStateResponse, MeetingState } from "./api-types";
import { isActiveMeetingState } from "./meeting-cache";

// Some older clients send only the record's ID, including on completion.
export function liveMicSessionId(message: ScriberWebSocketMessage | BackendStateResponse) {
  if (message.sessionId) return message.sessionId;
  const record = "session" in message ? message.session : "current" in message ? message.current : null;
  return String(record?.id ?? "") || null;
}

export function isLiveMicCaptureStatus(message: Extract<ScriberWebSocketMessage, { type: "state" | "status" }>) {
  return (
    !message.nativeCleanupPending &&
    (message.listening || message.recordingState === "initializing" || message.recordingState === "recording")
  );
}

/** Keep changes received during one bounded state read, scoped to the recording. */
export function createLiveMicSnapshotFence() {
  const request = new AbortController();
  let currentStateChanged = false;
  let startCleared = false;
  let cleanupCleared = false;
  let listeningSession: string | null | undefined;
  let warningOwner: string | null | undefined;
  const words = new Map<string | null, Extract<ScriberWebSocketMessage, { type: "transcript" }>[]>();
  const changedSessions = new Set<string>();
  const markCapture = (sessionId: string | null) => {
    listeningSession = sessionId;
    currentStateChanged = true;
  };
  return {
    signal: request.signal,
    cancel: () => request.abort(),
    release() {
      words.clear();
      changedSessions.clear();
      listeningSession = undefined;
      warningOwner = undefined;
    },
    beginRetry() {
      // The next read is newer than the first attempt's capture status.
      // Retain speech and scoped stops/deletions that must not be undone.
      currentStateChanged = false;
      startCleared = false;
      cleanupCleared = false;
      if (listeningSession) changedSessions.delete(listeningSession);
      listeningSession = undefined;
      warningOwner = undefined;
    },
    forget(sessionId: string) {
      changedSessions.add(sessionId);
      if (listeningSession === sessionId) listeningSession = undefined;
      return words.delete(sessionId);
    },
    observe(message: ScriberWebSocketMessage): void {
      if (message.type === "transcript") {
        const owner = message.sessionId || null;
        const frames = words.get(owner) ?? [];
        if (!message.isFinal && frames.at(-1)?.isFinal === false) frames.pop();
        frames.push(message);
        words.set(owner, frames);
      } else if (message.type === "input_warning") {
        warningOwner = message.sessionId || null;
      } else if (message.type === "state" || message.type === "session_started") {
        // The socket superseded the HTTP body. Keep the bounded deltas
        // available for the socket snapshot itself, then discard the fence.
        request.abort();
      } else if (["status", "transcribing", "session_finished", "error"].includes(message.type)) {
        // A rejected start has no recording. A former session's last status
        // can also arrive after its successor started, with both flags false.
        const sessionId = liveMicSessionId(message);
        if (message.type === "error" && !sessionId) return;
        if (message.type === "status" && isLiveMicCaptureStatus(message)) {
          markCapture(sessionId);
        } else if (!sessionId || sessionId === listeningSession) {
          listeningSession = undefined;
        }
        if (message.type === "status") {
          if (message.nativeCleanupPending || message.micStartPending) currentStateChanged = true;
          if (message.micStartPending === false) startCleared = true;
          if (message.nativeCleanupPending === false) cleanupCleared = true;
        }
        if (sessionId) changedSessions.add(sessionId);
        else currentStateChanged = true;
      }
    },
    recognizeMeter(sessionId: string) {
      if (currentStateChanged || changedSessions.has(sessionId) || !words.has(sessionId)) return false;
      markCapture(sessionId);
      return true;
    },
    wordsFor(sessionId: string | null, { newStart = false } = {}) {
      // Older backends did not attach session IDs. Only explicitly matching
      // words can belong to a newly announced recording.
      if (newStart) return sessionId ? words.get(sessionId) : undefined;
      return words.get(sessionId) ?? words.get(null) ?? [];
    },
    hasNewerWarning(sessionId: string | null) {
      return !request.signal.aborted && (warningOwner === null || warningOwner === sessionId);
    },
    acceptsPrefix(sessionId: string | null) {
      return listeningSession === sessionId;
    },
    acceptsSnapshot(state: BackendStateResponse): boolean {
      if (currentStateChanged) return false;
      const sessionId = liveMicSessionId(state);
      if (sessionId) return !changedSessions.has(sessionId);
      // When the producer is gone, these two controls can be the only
      // remaining evidence of the recording in a delayed HTTP response.
      return !((startCleared && state.micStartPending) || (cleanupCleared && state.nativeCleanupPending));
    },
  };
}

/** Follow the current capture while older recordings finish independently. */
export function createLiveMicSessionMessageGate(): (message: ScriberWebSocketMessage) => boolean {
  let activeSessionId: string | null = null;
  let finishedSessionId: string | null = null;
  let finalizing = false;
  return (message) => {
    const sessionId = liveMicSessionId(message);
    const capturing =
      message.type === "session_started" ||
      ((message.type === "state" || message.type === "status") && isLiveMicCaptureStatus(message));
    if (sessionId && sessionId === finishedSessionId && (capturing || message.type === "transcribing")) return false;
    if (message.type === "session_started" && sessionId && sessionId === activeSessionId) return false;
    if (
      message.type === "state" ||
      message.type === "session_started" ||
      (capturing && finalizing && sessionId && sessionId !== activeSessionId)
    ) {
      activeSessionId = sessionId;
      finalizing = !capturing;
      return true;
    }
    if (
      !["status", "audio_level", "input_warning", "transcript", "transcribing", "session_finished", "error"].includes(
        message.type,
      )
    ) {
      return true;
    }
    // A rejected second Start has no session. It cannot end a different capture.
    if (message.type === "error" && !sessionId && activeSessionId) return false;
    if (sessionId && activeSessionId && sessionId !== activeSessionId) {
      return false;
    }
    if (message.type === "session_finished" || message.type === "error") {
      finishedSessionId = sessionId ?? activeSessionId ?? finishedSessionId;
      activeSessionId = null;
      finalizing = false;
    } else if (message.type === "status" || message.type === "transcribing") {
      finalizing = !capturing;
      if (sessionId && sessionId !== finishedSessionId) activeSessionId = sessionId;
    }
    return true;
  };
}

export function trayMeetingState(phase: MeetingState | null) {
  const busy = phase !== null && isActiveMeetingState(phase);
  return { busy, active: phase === "recording", mode: busy ? `meeting-${phase}` : "meeting-idle" };
}

// Meeting updates are reconciled separately through the compact meeting cache.
export function isBusyForUpdatePrompt(message: ScriberWebSocketMessage): boolean | null {
  if (message.type === "transcribing" || message.type === "session_started") {
    return true;
  }
  if (message.type === "session_finished") {
    return false;
  }
  if (message.type === "state" || message.type === "status") {
    const recordingState = String(message.recordingState || "").toLowerCase();
    return Boolean(
      message.listening ||
      message.micStartPending ||
      message.nativeCleanupPending ||
      (message.type === "state" && message.backgroundProcessing) ||
      (message.type === "state" && message.voiceEnrollmentActive) ||
      message.transcribing ||
      (recordingState && !["idle", "completed", "failed", "stopped"].includes(recordingState)),
    );
  }
  return null;
}

export function trayRecordingStateFromMessage(
  message: ScriberWebSocketMessage,
): { active: boolean; mode: string } | null {
  if (message.type === "session_started") {
    return { active: true, mode: "initializing" };
  }
  if (message.type === "transcribing") {
    return { active: false, mode: "transcribing" };
  }
  if (message.type === "session_finished" || message.type === "error") {
    return { active: false, mode: "idle" };
  }
  if (message.type !== "state" && message.type !== "status") {
    return null;
  }

  const recordingState = String(message.recordingState || "").toLowerCase();
  if (message.nativeCleanupPending) return { active: true, mode: "cleanup" };
  if (message.micStartPending || recordingState === "initializing") {
    return { active: true, mode: "initializing" };
  }
  if (recordingState === "recording" || message.listening) {
    return { active: true, mode: "recording" };
  }
  if (recordingState === "finalizing" || message.transcribing) {
    return { active: false, mode: "transcribing" };
  }
  if (["idle", "completed", "failed", "stopped"].includes(recordingState)) {
    return { active: false, mode: "idle" };
  }
  return null;
}
