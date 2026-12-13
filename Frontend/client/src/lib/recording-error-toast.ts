import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { translateNow } from "@/i18n";
import type { SettingsResponse } from "@/lib/api-types";
import { queryClient } from "@/lib/queryClient";
import { dictationHelp, dictationTranscriptHelp, type DictationHelp } from "@/lib/dictation-help";

type RecordingErrorMessage = Extract<ScriberWebSocketMessage, { type: "error" }>;
type SessionFinishedMessage = Extract<ScriberWebSocketMessage, { type: "session_finished" }>;

const MAX_REPORTED_ERROR_SESSIONS = 32;
type ToastFn = (args: { title: string; description: string; variant: "destructive"; duration: number }) => void;

let lastToastKey = "";
let lastToastAt = 0;

/** A missing provider name can come from older backends. Reuse the loaded setting without querying on failure. */
export function currentDictationContext() {
  return {
    model: queryClient.getQueryData<SettingsResponse>(["/api/settings"])?.defaultSttService,
    offline: globalThis.navigator?.onLine === false,
  };
}

function cleanText(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

/** Remember a session whose specific `error` event has already been shown. */
export function rememberReportedErrorSession(reportedSessionIds: Set<string>, sessionId: unknown): void {
  const id = cleanText(sessionId);
  if (!id) return;
  reportedSessionIds.delete(id);
  reportedSessionIds.add(id);
  while (reportedSessionIds.size > MAX_REPORTED_ERROR_SESSIONS) {
    const oldest = reportedSessionIds.values().next().value;
    if (oldest === undefined) break;
    reportedSessionIds.delete(oldest);
  }
}

/**
 * Toast for a failed `session_finished`, unless its `error` event already
 * reported the session. Only one toast is visible at a time, so a generic
 * fallback here would replace the actionable provider message.
 */
export function failedSessionToastMessage(
  msg: SessionFinishedMessage,
  reportedSessionIds: Set<string>,
): DictationHelp | null {
  if (cleanText(msg.session?.status).toLowerCase() !== "failed") return null;
  const sessionId = cleanText(msg.sessionId) || (msg.session?.id != null ? String(msg.session.id) : "");
  if (sessionId && reportedSessionIds.delete(sessionId)) return null;
  return dictationTranscriptHelp(msg.session, currentDictationContext());
}

export function showRecordingErrorToast(toast: ToastFn, msg: RecordingErrorMessage) {
  showDictationToast(toast, dictationHelp({ ...msg, ...currentDictationContext() }), msg.sessionId);
}

export function showDictationToast(toast: ToastFn, help: DictationHelp, sessionId?: unknown): void {
  // REST and WebSocket can both reject the same command. Keep diagnostics
  // out of the deduplication key as well as out of the visible message.
  const key = help.kind + ":" + cleanText(sessionId);
  const now = Date.now();
  if (key === lastToastKey && now - lastToastAt < 2500) return;
  lastToastKey = key;
  lastToastAt = now;
  toast({
    title: translateNow(help.title),
    description: translateNow(help.guidance),
    variant: "destructive",
    duration: 8000,
  });
}
