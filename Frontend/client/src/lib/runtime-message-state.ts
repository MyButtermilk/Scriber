import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import type { MeetingState } from "./api-types";
import { isActiveMeetingState } from "./meeting-cache";

/** Keep only lifecycle changes received during one bounded state request. */
export function createLiveMicSnapshotFence() {
  let currentStateChanged = false;
  // Undefined means no newer words. Null is an event from an older client without session IDs.
  let finalOwner: string | null | undefined;
  let interimOwner: string | null | undefined;
  const changedSessions = new Set<string>();
  return {
    observe(message: ScriberWebSocketMessage): void {
      if (message.type === "transcript") {
        interimOwner = message.sessionId || null;
        if (message.isFinal) finalOwner = interimOwner;
      } else if (
        message.type === "state" ||
        message.type === "session_started" ||
        (message.type === "status" && typeof message.nativeCleanupPending === "boolean")
      ) {
        currentStateChanged = true;
      } else if (["status", "transcribing", "session_finished", "error"].includes(message.type)) {
        if (message.sessionId) changedSessions.add(message.sessionId);
        else currentStateChanged = true;
      }
    },
    newerText(sessionId: string | null | undefined) {
      const newer = (owner: string | null | undefined) =>
        owner === null || (owner !== undefined && owner === sessionId);
      return { preserveFinalText: newer(finalOwner), preserveInterimText: newer(interimOwner) };
    },
    acceptsSnapshot(snapshot: { sessionId?: string | null }): boolean {
      return !currentStateChanged && (!snapshot.sessionId || !changedSessions.has(snapshot.sessionId));
    },
  };
}

/** Follow the current capture while older recordings finish independently. */
export function createLiveMicSessionMessageGate(): (message: ScriberWebSocketMessage) => boolean {
  let activeSessionId: string | null = null;
  return (message) => {
    const sessionId = typeof message.sessionId === "string" && message.sessionId ? message.sessionId : null;
    if (message.type === "state" || message.type === "session_started") {
      activeSessionId = sessionId;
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
      activeSessionId = null;
    } else if (sessionId && !activeSessionId) {
      activeSessionId = sessionId;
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
