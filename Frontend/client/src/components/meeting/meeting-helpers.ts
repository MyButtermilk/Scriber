import { infiniteQueryOptions, type QueryClient } from "@tanstack/react-query";
import type { ScriberWebSocketMessage } from "@/contexts/WebSocketContext";
import { apiUrl } from "@/lib/backend";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";
import { applyMeetingSummaryEvent, MEETING_HISTORY_QUERY_KEY, refreshMeetingDetail } from "@/lib/meeting-cache";
import { getBackendSession } from "@/lib/backend-session";
import { isAutoMeetingTitle } from "@/lib/meeting-display";
import { formatMeetingOffset } from "@/lib/meeting-playback";
import type { TranslationValues } from "@/i18n";
import type { MeetingImportJob, MeetingProcessingComponent, MeetingsResponse, MeetingState } from "@/lib/api-types";
import { discardMeetingNotes } from "./meeting-note-sessions";

export const GEMINI_KEY_FALLBACK_STATUS = "Gemini API key was rejected; continuing with OpenRouter fallback";
export const OPEN_STATES = new Set<MeetingState>([
  "starting",
  "recording",
  "paused",
  "stopping",
  "finalizing",
  "analyzing",
]);
export const TERMINAL_MEETING_STATES = new Set<MeetingState>([
  "ready",
  "capture_failed",
  "finalization_failed",
  "analysis_failed",
  "interrupted",
  "discarded",
]);

type StateEvent = Extract<ScriberWebSocketMessage, { type: "meeting_state" }>;
const applied = new WeakMap<QueryClient, WeakSet<StateEvent>>();

export function isMeetingContentEvent(message: ScriberWebSocketMessage) {
  return message.type === "meeting_segment" || message.type === "meeting_checkpoint" || message.type === "meeting_note";
}

// The bar and workspace receive the same object. Refreshing twice cancels
// the first detail read. A new message, even for the same state, stays valid.
export function applyMeetingStateEvent(client: QueryClient, event: StateEvent) {
  let seen = applied.get(client);
  if (!seen) {
    seen = new WeakSet<StateEvent>();
    applied.set(client, seen);
  }
  if (seen.has(event)) return;
  seen.add(event);
  const { meeting } = event;
  applyMeetingSummaryEvent(client, meeting);
  if (meeting.state === "discarded") {
    discardMeetingNotes(client, meeting.id);
    void client.invalidateQueries({ queryKey: ["/api/meetings", meeting.id], exact: true, refetchType: "none" });
  } else if (TERMINAL_MEETING_STATES.has(meeting.state)) {
    void refreshMeetingDetail(client, meeting.id);
  }
}

export type MeetingWorkspaceView = "overview" | "transcript" | "decisions" | "actions" | "questions" | "notes" | "chat";
export type MeetingReprocessMode = "speaker_identity" | "full_transcript";
export type Translate = (source: string, values?: TranslationValues) => string;
export type FormatDate = (value: Date | number | string, options?: Intl.DateTimeFormatOptions) => string;
export type FormatNumber = (value: number, options?: Intl.NumberFormatOptions) => string;
export const MEETING_WORKSPACE_VIEWS: ReadonlyArray<readonly [MeetingWorkspaceView, string]> = [
  ["overview", "Overview"],
  ["transcript", "Transcript"],
  ["decisions", "Decisions"],
  ["actions", "Action items"],
  ["questions", "Open questions"],
  ["notes", "Notes"],
  ["chat", "Ask meeting"],
];

export function processingComponentLabel(component: MeetingProcessingComponent | undefined, t: Translate): string {
  if (!component) return t("Not recorded for this meeting");
  if (!component.used) return t("Not used");
  return [component.engine, component.model].filter(Boolean).join(" · ") || t("Used");
}

export function processingComponentModeLabel(
  component: MeetingProcessingComponent | undefined,
  t: Translate,
  formatNumber: FormatNumber,
): string {
  if (!component) return "";
  const labels: Record<string, string> = {
    local_fallback: "Local fallback after transcription",
    provider_native: "Included by the transcription provider",
    audio_segmentation: "Used to find speech in the recording",
    live_preview_boundaries: "Used for live-preview turn boundaries",
    not_requested: "Not requested for this meeting",
    failed_or_unavailable: "Requested, but failed or was unavailable",
    ready_no_completed_turns: "Ready, but no complete turn required analysis",
    no_live_session_evidence: "No completed live-session evidence was recorded",
  };
  const label = t(labels[component.mode] || component.mode.replaceAll("_", " "));
  if (component.analysisCount)
    return `${label} · ${t(component.analysisCount === 1 ? "{{count}} analysis" : "{{count}} analyses", { count: formatNumber(component.analysisCount) })}`;
  if (component.failureCount)
    return `${label} · ${t(component.failureCount === 1 ? "{{count}} failure" : "{{count}} failures", { count: formatNumber(component.failureCount) })}`;
  return component.mode === "not_used" ? "" : label;
}

export function stateLabel(state: MeetingState, t: Translate): string {
  const labels: Record<MeetingState, string> = {
    starting: "Starting",
    recording: "Recording",
    paused: "Paused",
    stopping: "Saving",
    finalizing: "Creating transcript",
    analyzing: "Creating meeting brief",
    ready: "Ready",
    capture_failed: "Recording stopped",
    finalization_failed: "Transcript needs attention",
    analysis_failed: "Meeting brief is not ready yet",
    interrupted: "Recording interrupted",
    discarded: "Discarded",
  };
  return t(labels[state]);
}

export function stateTone(state: MeetingState): string {
  if (state === "recording") return "border-destructive/35 bg-destructive/10 text-destructive";
  if (["capture_failed", "finalization_failed", "analysis_failed", "interrupted"].includes(state)) {
    return "border-warning/35 bg-warning/10 text-warning";
  }
  if (state === "ready") return "border-success/35 bg-success/10 text-success";
  return "border-info/35 bg-info/10 text-info";
}

export function formatMoment(value: string | null, formatDate: FormatDate): string {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "-";
  return formatDate(date, { dateStyle: "medium", timeStyle: "short" });
}

/** Display-only title: the store's generated `Meeting YYYY-MM-DD` repeats the date shown beside it. */
export function meetingDisplayTitle(title: string, t: Translate): string {
  return isAutoMeetingTitle(title) ? t("Untitled meeting") : title;
}

/** Rows stay quiet when a meeting is ready; only deviating states are shown. */
export function meetingRowStateTone(state: MeetingState): string {
  if (state === "recording") return "text-destructive";
  if (["capture_failed", "finalization_failed", "analysis_failed", "interrupted"].includes(state)) {
    return "text-warning";
  }
  return "text-foreground/70";
}

export function localCalendarDate(value = new Date()): string {
  const year = value.getFullYear();
  const month = String(value.getMonth() + 1).padStart(2, "0");
  const day = String(value.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

export function localCalendarDayWindow(value = new Date()): { start: string; end: string } {
  const start = new Date(value.getFullYear(), value.getMonth(), value.getDate());
  const end = new Date(value.getFullYear(), value.getMonth(), value.getDate() + 1);
  return { start: start.toISOString(), end: end.toISOString() };
}

export const formatOffset = formatMeetingOffset;

export function formatImportDuration(seconds: number | null, t: Translate): string {
  if (seconds == null || !Number.isFinite(seconds)) return t("Duration checked during import");
  const rounded = Math.max(0, Math.round(seconds));
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor((rounded % 3600) / 60);
  const remainder = rounded % 60;
  return hours > 0
    ? `${hours}:${String(minutes).padStart(2, "0")}:${String(remainder).padStart(2, "0")}`
    : `${minutes}:${String(remainder).padStart(2, "0")}`;
}

export function formatImportBytes(bytes: number, formatNumber: FormatNumber): string {
  if (bytes < 1024 * 1024) return `${formatNumber(Math.max(1, Math.round(bytes / 1024)))} KB`;
  if (bytes < 1024 * 1024 * 1024)
    return `${formatNumber(bytes / (1024 * 1024), { minimumFractionDigits: 1, maximumFractionDigits: 1 })} MB`;
  return `${formatNumber(bytes / (1024 * 1024 * 1024), { minimumFractionDigits: 2, maximumFractionDigits: 2 })} GB`;
}

export function formatCapacity(seconds: number | null | undefined, t: Translate, formatNumber: FormatNumber): string {
  if (seconds == null || !Number.isFinite(seconds)) return t("Not verified");
  const hours = Math.max(0, seconds) / 3_600;
  if (hours >= 10) return `${formatNumber(Math.floor(hours))} h`;
  if (hours >= 1) return `${formatNumber(hours, { minimumFractionDigits: 1, maximumFractionDigits: 1 })} h`;
  return `${formatNumber(Math.max(1, Math.floor(seconds / 60)))} min`;
}

export const TERMINAL_IMPORT_STATES = new Set(["failed", "canceled", "completed"]);

/** Backend readiness messages name the provider in English. */
export function setupProblem(reason: string, t: Translate): string {
  const provider = /^(.+?)(?: \(.+\))? API Key is missing\.$/.exec(reason)?.[1];
  return provider ? t("Add your API key for {{provider}} to create the final transcript.", { provider }) : t(reason);
}

export function importStateTone(state: MeetingImportJob["state"]): string {
  if (state === "failed") return "text-warning";
  if (state === "canceled") return "text-muted-foreground";
  if (state === "finalizing" || state === "committing") return "text-info";
  return "text-primary";
}

export const MEETING_DETAIL_STALE_TIME_MS = 30_000;

export function fetchJson<T>(path: string, signal?: AbortSignal, unavailable?: () => T): Promise<T> {
  // Keep the deadline and navigation cancellation active through the body,
  // so an incomplete response cannot retain a pending detail read forever.
  return fetchAndReadWithTimeout(apiUrl(path), { credentials: "include", signal }, 15_000, async (response) => {
    // A denied or missing document must replace the cached detail. A
    // temporary transport failure should leave the last known version intact.
    if (unavailable && [401, 403, 404, 410].includes(response.status)) return unavailable();
    if (!response.ok) throw new Error(`Request failed (${response.status})`);
    return response.json() as Promise<T>;
  });
}

export const meetingHistoryOptions = infiniteQueryOptions({
  queryKey: MEETING_HISTORY_QUERY_KEY,
  queryFn: ({ pageParam, signal }) =>
    fetchJson<MeetingsResponse>(`/api/meetings?limit=100&offset=${pageParam}`, signal),
  initialPageParam: 0,
  getNextPageParam: (lastPage) => {
    const nextOffset = lastPage.offset + lastPage.items.length;
    return nextOffset < lastPage.total && nextOffset > lastPage.offset ? nextOffset : undefined;
  },
  staleTime: 10_000,
});

/** A passage to scroll to. A citation also brings it into view on the page. */
export interface ReviewTarget {
  id: string;
  reveal?: boolean;
  /** The control that asked for it. The focus moves on only from there. */
  from?: Element | null;
}

export function waitForRouteCommit(): Promise<void> {
  return new Promise((resolve) => {
    window.requestAnimationFrame(() => {
      window.requestAnimationFrame(() => resolve());
    });
  });
}

export function removeMeetingQueriesAfterRouteCommit(queryClient: QueryClient, meetingId: string): void {
  const session = getBackendSession();
  void waitForRouteCommit().then(() => {
    if (session !== getBackendSession()) return;
    queryClient.removeQueries({ queryKey: ["/api/meetings", meetingId] });
  });
}
