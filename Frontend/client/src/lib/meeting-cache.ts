import type { InfiniteData, QueryClient } from "@tanstack/react-query";
import { REST_API_VERSION } from "./api-types";
import { applySpeakerAssignmentConfirmation } from "./meeting-speaker-assignments";
import type {
  MeetingActionItem,
  MeetingCapabilities,
  MeetingDetail,
  MeetingNote,
  MeetingProcessingProgress,
  MeetingSegment,
  MeetingSpeakerAssignmentConfirmationResponse,
  MeetingSpeakerAssignmentsResponse,
  MeetingState,
  MeetingSummary,
  MeetingsResponse,
  MeetingTranscriptCheckpoint,
  SpeakerProfilesResponse,
  SpeakerProfileSummary,
} from "@/lib/api-types";

const ACTIVE_MEETING_STATES = new Set<MeetingState>([
  "starting",
  "recording",
  "paused",
  "stopping",
  "finalizing",
  "analyzing",
]);
const PROCESSING_MEETING_STATES = new Set<MeetingState>(["stopping", "finalizing", "analyzing"]);

/**
 * The compact active-meeting query and paginated library intentionally use
 * different cache shapes. Sharing one key lets a preload or the global pill
 * seed a flat response that crashes `useInfiniteQuery` before Meetings renders.
 */
export const MEETING_LIST_QUERY_KEY = ["/api/meetings"] as const;
export const MEETING_HISTORY_QUERY_KEY = ["/api/meetings", "history"] as const;
// The global pill only consumes `activeMeeting`, which the backend returns
// independently of the paginated `items` list. Keep the bootstrap payload
// bounded; the Meetings page owns the separate 100-row history query.
export const ACTIVE_MEETING_QUERY_PATH = "/api/meetings?limit=1";

export function isActiveMeetingState(state: MeetingState): boolean {
  return ACTIVE_MEETING_STATES.has(state);
}

/**
 * A connected websocket is normally the completion authority. Processing
 * states still poll because their terminal event may have happened while this
 * route was unmounted; disconnected capture states poll until the socket is
 * back. Terminal detail snapshots stop the interval automatically.
 */
export function meetingDetailRefetchInterval(
  state: MeetingState | null | undefined,
  websocketConnected: boolean,
): number | false {
  if (!state || !isActiveMeetingState(state)) return false;
  return !websocketConnected || PROCESSING_MEETING_STATES.has(state) ? 2_000 : false;
}

function isOlderMeetingSummary(incoming: MeetingSummary, current: MeetingSummary | null | undefined): boolean {
  if (!current || current.id !== incoming.id) return false;
  const incomingUpdatedAt = new Date(incoming.updatedAt).getTime();
  const currentUpdatedAt = new Date(current.updatedAt).getTime();
  return (
    Number.isFinite(incomingUpdatedAt) && Number.isFinite(currentUpdatedAt) && incomingUpdatedAt < currentUpdatedAt
  );
}

function hasNewerMeetingSummary(
  incoming: MeetingSummary,
  current: ReadonlyArray<MeetingSummary | null | undefined>,
): boolean {
  return current.some((candidate) => isOlderMeetingSummary(incoming, candidate));
}

function compareMeetingSegments(left: MeetingSegment, right: MeetingSegment): number {
  return left.startMs - right.startMs || left.sequence - right.sequence || left.id.localeCompare(right.id);
}

/**
 * Merge one websocket segment into the cached transcript.
 *
 * Every live segment of a long Meeting arrives through this function, so it
 * must stay linear: one scan plus a binary-search insertion instead of a full
 * re-sort per event. Unsorted input or comparator ties fall back to the stable
 * full sort so the result is always identical to replace/append-then-sort.
 */
export function mergeMeetingSegment(current: MeetingSegment[], incoming: MeetingSegment): MeetingSegment[] {
  let index = -1;
  let hasCanonical = false;
  let sorted = true;
  let previousStartMs = Number.NEGATIVE_INFINITY;
  for (let position = 0; position < current.length; position += 1) {
    const item = current[position];
    if (item.revision === "canonical") hasCanonical = true;
    if (index < 0 && item.id === incoming.id) index = position;
    if (sorted) {
      // Cheap numeric check first; the full comparator (and localeCompare) runs only on ties.
      const startMs = item.startMs;
      if (
        startMs < previousStartMs ||
        (startMs === previousStartMs && compareMeetingSegments(current[position - 1], item) > 0)
      ) {
        sorted = false;
      }
      previousStartMs = startMs;
    }
  }
  if (incoming.revision === "live" && hasCanonical) {
    return current;
  }
  if (sorted) {
    const next = current.slice();
    if (index >= 0) next.splice(index, 1);
    let low = 0;
    let high = next.length;
    while (low < high) {
      const middle = (low + high) >>> 1;
      if (compareMeetingSegments(next[middle], incoming) <= 0) low = middle + 1;
      else high = middle;
    }
    if (low === 0 || compareMeetingSegments(next[low - 1], incoming) !== 0) {
      next.splice(low, 0, incoming);
      return next;
    }
  }
  const next =
    index >= 0 ? current.map((item, itemIndex) => (itemIndex === index ? incoming : item)) : [...current, incoming];
  next.sort(compareMeetingSegments);
  return next;
}

/** Keep one processing run monotonic across websocket events and detail polls. */
export function mergeMeetingProcessingProgress(
  current: MeetingProcessingProgress | null | undefined,
  incoming: MeetingProcessingProgress,
): MeetingProcessingProgress {
  if (!current) return incoming;
  const phaseRank = { finalize: 0, analysis: 1 } as const;
  if (phaseRank[incoming.phase] < phaseRank[current.phase]) return current;
  if (incoming.phase === current.phase && incoming.progress < current.progress) return current;
  if (
    incoming.phase === current.phase &&
    incoming.progress === current.progress &&
    incoming.updatedAt < current.updatedAt
  )
    return current;
  return incoming;
}

/** Preserve progress in the route-persistent detail cache while it is mounted. */
export function applyMeetingProgressEvent(
  queryClient: QueryClient,
  meetingId: string,
  incoming: MeetingProcessingProgress,
): void {
  queryClient.setQueryData<MeetingDetail>(["/api/meetings", meetingId], (current) =>
    current
      ? {
          ...current,
          processingProgress: mergeMeetingProcessingProgress(current.processingProgress, incoming),
        }
      : current,
  );
}

// The server exposes the newest active meeting. A background analysis of an
// older one must not take over the controls for a newer recording.
function nextActiveMeeting(current: MeetingSummary | null, incoming: MeetingSummary) {
  if (!isActiveMeetingState(incoming.state)) return current?.id === incoming.id ? null : current;
  if (current && current.id !== incoming.id && Date.parse(current.createdAt) > Date.parse(incoming.createdAt)) {
    return current;
  }
  return incoming;
}

// Outside the workspace, keep the last usable snapshot and request one
// fresh detail when it reopens. Ignore further events and unopened IDs.
export function deferClosedMeetingUpdate(client: QueryClient, meetingId: string): boolean {
  const queryKey = ["/api/meetings", meetingId];
  const cached = client.getQueryState(queryKey);
  // A speculative read already in flight must see the newer cache write.
  if (cached?.fetchStatus === "fetching") return false;
  if (cached?.data && !cached.isInvalidated) {
    void client.invalidateQueries({ queryKey, exact: true, type: "inactive", refetchType: "none" });
  }
  return true;
}

// setQueryData treats a patch as a fresh response. A pause, title change
// or pending note save must not erase a previously missed live update.
function patchMeetingDetail(
  client: QueryClient,
  meetingId: string,
  patch: (current: MeetingDetail | undefined) => MeetingDetail | undefined,
) {
  const queryKey = ["/api/meetings", meetingId];
  const stale = client.getQueryState(queryKey)?.isInvalidated;
  client.setQueryData<MeetingDetail>(queryKey, patch);
  if (stale) void client.invalidateQueries({ queryKey, exact: true, refetchType: "none" });
}

export function applyMeetingSummaryEvent(queryClient: QueryClient, meeting: MeetingSummary): void {
  queryClient.setQueryData<MeetingsResponse>(MEETING_LIST_QUERY_KEY, (current) => {
    if (!current) {
      // A socket event may arrive while the first compact read is pending.
      if (
        !isActiveMeetingState(meeting.state) &&
        !queryClient.isFetching({ queryKey: MEETING_LIST_QUERY_KEY, exact: true })
      )
        return;
      return {
        apiVersion: REST_API_VERSION,
        items: [meeting],
        total: 1,
        limit: 1,
        offset: 0,
        activeMeeting: nextActiveMeeting(null, meeting),
      };
    }
    const index = current.items.findIndex((item) => item.id === meeting.id);
    if (hasNewerMeetingSummary(meeting, [current.items[index], current.activeMeeting])) return current;
    const items =
      index >= 0
        ? current.items.map((item, itemIndex) => (itemIndex === index ? meeting : item))
        : [meeting, ...current.items].slice(0, current.limit);
    return {
      ...current,
      items,
      total: Math.max(current.total, current.items.length) + (index >= 0 ? 0 : 1),
      activeMeeting: nextActiveMeeting(current.activeMeeting, meeting),
    };
  });
  queryClient.setQueryData<InfiniteData<MeetingsResponse, number>>(MEETING_HISTORY_QUERY_KEY, (current) => {
    if (!current) return current;
    const loaded = current.pages.flatMap((page) => page.items);
    if (
      hasNewerMeetingSummary(meeting, [
        ...loaded.filter((item) => item.id === meeting.id),
        ...current.pages.map((page) => page.activeMeeting),
      ])
    )
      return current;
    const index = loaded.findIndex((item) => item.id === meeting.id);
    const items =
      index >= 0 ? loaded.map((item, itemIndex) => (itemIndex === index ? meeting : item)) : [meeting, ...loaded];
    const total = Math.max(current.pages[0]?.total ?? 0, loaded.length) + (index >= 0 ? 0 : 1);
    let cursor = 0;
    const pages = current.pages.map((page) => {
      const limit = Math.max(1, page.limit || 100);
      const pageItems = items.slice(cursor, cursor + limit);
      const offset = cursor;
      cursor += pageItems.length;
      return {
        ...page,
        items: pageItems,
        total,
        offset,
        activeMeeting: nextActiveMeeting(page.activeMeeting, meeting),
      };
    });
    return {
      ...current,
      pages,
    };
  });
  queryClient.setQueryData<MeetingCapabilities>(["/api/meetings/capabilities"], (current) => {
    if (!current || isOlderMeetingSummary(meeting, current.activeMeeting)) return current;
    return {
      ...current,
      activeMeeting: nextActiveMeeting(current.activeMeeting, meeting),
    };
  });
  patchMeetingDetail(queryClient, meeting.id, (current) => {
    if (!current || isOlderMeetingSummary(meeting, current)) return current;
    return {
      ...current,
      ...meeting,
    };
  });
}

export function applyMeetingSegmentEvent(queryClient: QueryClient, meetingId: string, segment: MeetingSegment): void {
  queryClient.setQueryData<MeetingDetail>(["/api/meetings", meetingId], (current) =>
    current
      ? {
          ...current,
          segments: mergeMeetingSegment(current.segments, segment),
        }
      : current,
  );
}

// Merge only the small set of new rows into the sorted transcript. Repeated
// interim words for the same turn have already been replaced in the map.
function mergeLiveBatch(current: MeetingSegment[], pending: Map<string, MeetingSegment>) {
  const incoming = [...pending.values()].sort(compareMeetingSegments);
  const result: MeetingSegment[] = [];
  let head = 0;
  let previous: MeetingSegment | undefined;
  for (const row of current) {
    if (row.revision === "canonical") return current;
    if (previous && compareMeetingSegments(previous, row) >= 0) {
      // Older unsorted snapshots retain the individual merge semantics.
      return [...pending.values()].reduce(mergeMeetingSegment, current);
    }
    previous = row;
    if (pending.has(row.id)) continue;
    while (head < incoming.length && compareMeetingSegments(incoming[head], row) < 0) result.push(incoming[head++]);
    result.push(row);
  }
  while (head < incoming.length) result.push(incoming[head++]);
  return result;
}

/** Unfinished words exist only in the socket events. Keep just the latest
 * reference per turn while the selected transcript isn't being displayed. */
export function createLiveSegmentBatch(client: QueryClient, meetingId: string) {
  const pending = new Map<string, MeetingSegment>();
  const flush = () => {
    if (!pending.size) return;
    patchMeetingDetail(client, meetingId, (current) => {
      // The completed transcript may legitimately contain no speech.
      if (!current || current.state === "ready" || current.state === "discarded") return;
      const segments = mergeLiveBatch(current.segments, pending);
      return segments === current.segments ? undefined : { ...current, segments };
    });
    pending.clear();
  };
  return {
    flush,
    add(segment: MeetingSegment) {
      pending.set(segment.id, segment);
      if (pending.size >= 32) flush();
    },
  };
}

export function applyMeetingCheckpointEvent(
  queryClient: QueryClient,
  meetingId: string,
  checkpoint: MeetingTranscriptCheckpoint,
): void {
  queryClient.setQueryData<MeetingDetail>(["/api/meetings", meetingId], (current) => {
    if (!current) return current;
    const index = current.transcriptCheckpoints.findIndex((item) => item.id === checkpoint.id);
    const transcriptCheckpoints =
      index >= 0
        ? current.transcriptCheckpoints.map((item, itemIndex) => (itemIndex === index ? checkpoint : item))
        : [...current.transcriptCheckpoints, checkpoint];
    transcriptCheckpoints.sort(
      (left, right) => left.commitOrdinal - right.commitOrdinal || left.sequence - right.sequence,
    );
    return { ...current, transcriptCheckpoints };
  });
}

/** Apply a returned action-item update only to the Meeting that was mutated. */
export function applyMeetingActionItem(queryClient: QueryClient, meetingId: string, item: MeetingActionItem): void {
  if (item.meetingId !== meetingId) return;
  queryClient.setQueryData<MeetingDetail>(["/api/meetings", meetingId], (current) => {
    if (!current) return current;
    const index = current.actionItems.findIndex((value) => value.id === item.id);
    const actionItems =
      index >= 0
        ? current.actionItems.map((value, itemIndex) => (itemIndex === index ? item : value))
        : [...current.actionItems, item];
    return { ...current, actionItems };
  });
}

/** Apply a returned or websocket note without refetching the complete transcript. */
export function applyMeetingNoteEvent(queryClient: QueryClient, meetingId: string, note: MeetingNote): void {
  if (note.meetingId !== meetingId) return;
  patchMeetingDetail(queryClient, meetingId, (current) => {
    if (!current) return current;
    const index = current.notes.findIndex((item) => item.id === note.id);
    // Writer generations are scoped to one client. Use server time across
    // writers when HTTP and websocket delivery reach us out of order.
    if (index >= 0 && Date.parse(note.updatedAt) < Date.parse(current.notes[index].updatedAt)) return current;
    const notes =
      index >= 0
        ? current.notes.map((item, itemIndex) => (itemIndex === index ? note : item))
        : [...current.notes, note];
    return { ...current, notes };
  });
}

/** Only the confirmed name applies to this meeting. Keep the durable voice and all other suggestions intact. */
export function applyMeetingSpeakerAssignment(
  queryClient: QueryClient,
  meetingId: string,
  response: MeetingSpeakerAssignmentConfirmationResponse,
): void {
  const { speakerId, displayName, source } = response.assignment;
  queryClient.setQueryData<MeetingDetail>(["/api/meetings", meetingId], (current) =>
    current
      ? {
          ...current,
          speakers: current.speakers.map((speaker) =>
            speaker.id === speakerId
              ? {
                  ...speaker,
                  displayName,
                  displayNameSource: source ? "manual" : speaker.label === displayName ? "anonymous" : "profile",
                }
              : speaker,
          ),
          segments: current.segments.map((segment) =>
            segment.speakerId === speakerId
              ? {
                  ...segment,
                  speakerLabel: displayName,
                }
              : segment,
          ),
          actionItems: current.actionItems.map((item) =>
            item.ownerSpeakerId === speakerId
              ? {
                  ...item,
                  owner: displayName,
                }
              : item,
          ),
        }
      : current,
  );
  queryClient.setQueryData<MeetingSpeakerAssignmentsResponse>(
    ["/api/meetings", meetingId, "speaker-assignments"],
    (current) => applySpeakerAssignmentConfirmation(current, response),
  );
  void queryClient.invalidateQueries({ queryKey: ["/api/meetings", meetingId, "email-preview"], exact: true });
  // Clearing an alias may restore a durable profile or an anonymous label.
  if (!source) void refreshMeetingDetail(queryClient, meetingId);
}

export type SavedVoiceName = Pick<SpeakerProfileSummary, "id" | "displayName" | "isNamed" | "updatedAt">;

/** A library rename affects automatic matches, never a manually assigned meeting name. */
export function applySavedVoiceName(client: QueryClient, profile: SavedVoiceName) {
  const profiles = ["/api/meetings/speaker-profiles"];
  client.setQueryData<SpeakerProfilesResponse>(
    profiles,
    (current) =>
      current && {
        ...current,
        items: current.items.map((item) =>
          item.id === profile.id
            ? {
                ...item,
                displayName: profile.displayName,
                isNamed: profile.isNamed,
                updatedAt: profile.updatedAt,
              }
            : item,
        ),
      },
  );
  client.setQueriesData<MeetingSpeakerAssignmentsResponse>(
    { predicate: ({ queryKey: key }) => key[0] === "/api/meetings" && key[2] === "speaker-assignments" },
    (current) =>
      current && {
        ...current,
        items: current.items.map((item) => {
          if (item.profileId !== profile.id && item.profileMatch?.profileId !== profile.id) return item;
          return {
            ...item,
            profileDisplayName: profile.displayName,
            profileIsNamed: profile.isNamed,
            profileMatch:
              item.profileMatch?.profileId === profile.id
                ? { ...item.profileMatch, displayName: profile.displayName }
                : item.profileMatch,
          };
        }),
      },
  );
  // The backend owns match thresholds. Reload only linked meeting details so
  // unrelated, one-off speaker suggestions survive this change.
  void client.invalidateQueries({
    predicate: ({ queryKey: key, state }) =>
      key[0] === "/api/meetings" &&
      key.length === 2 &&
      Boolean((state.data as MeetingDetail | undefined)?.speakers?.some((s) => s.profileId === profile.id)),
  });
  void client.invalidateQueries({ queryKey: profiles, exact: true });
}

/** A split invalidates the local match, but preserves unrelated paid suggestions. */
export function applyMeetingSpeakerProfileSplit(
  queryClient: QueryClient,
  meetingId: string,
  speakerId: string,
  newProfileId: string,
): void {
  queryClient.setQueryData<MeetingSpeakerAssignmentsResponse>(
    ["/api/meetings", meetingId, "speaker-assignments"],
    (current) =>
      current
        ? {
            ...current,
            items: current.items.map((item) =>
              item.speakerId === speakerId
                ? {
                    ...item,
                    profileId: newProfileId,
                    profileDisplayName: null,
                    profileIsNamed: false,
                    profileMatch: null,
                    suggestions: item.suggestions.filter((suggestion) => suggestion.source !== "voice_profile"),
                  }
                : item,
            ),
          }
        : current,
  );
}

/** Refresh only the two collection shapes; child queries are intentionally excluded. */
export async function refreshMeetingCollections(queryClient: QueryClient): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: MEETING_LIST_QUERY_KEY, exact: true }),
    queryClient.invalidateQueries({ queryKey: MEETING_HISTORY_QUERY_KEY, exact: true }),
  ]);
}

/** Refresh exactly one Meeting detail and never its deliveries/assignment/email children. */
export async function refreshMeetingDetail(queryClient: QueryClient, meetingId: string): Promise<void> {
  if (!meetingId) return;
  await queryClient.invalidateQueries({ queryKey: ["/api/meetings", meetingId], exact: true });
}

/** A profile merge is global: stale names may exist in every Meeting using either profile. */
export async function refreshAllMeetingSpeakerIdentityCaches(queryClient: QueryClient): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({
      predicate: (query) => {
        const key = query.queryKey;
        if (key[0] !== "/api/meetings") return false;
        if (key.length === 2) return key[1] !== "history";
        return key.length === 3 && key[2] === "speaker-assignments";
      },
    }),
    queryClient.invalidateQueries({ queryKey: ["/api/meetings/speaker-profiles"] }),
  ]);
}

export async function refreshMeetingCapabilities(queryClient: QueryClient): Promise<void> {
  await queryClient.invalidateQueries({ queryKey: ["/api/meetings/capabilities"], exact: true });
}

export async function refreshActiveMeeting(queryClient: QueryClient): Promise<void> {
  await queryClient.invalidateQueries({ queryKey: MEETING_LIST_QUERY_KEY, exact: true });
}

export function isMeetingWebSocketReconnect(
  hasConnected: boolean,
  wasConnected: boolean,
  isConnected: boolean,
): boolean {
  return isConnected && hasConnected && !wasConnected;
}

export function isNewMeetingSetupEnabled(selectedId: string): boolean {
  return !selectedId;
}

export function applyMeetingTranscriptEditedEvent(
  queryClient: QueryClient,
  meetingId: string,
  segment: MeetingSegment,
  transcriptEditVersion: number,
): void {
  queryClient.setQueryData<MeetingDetail>(["/api/meetings", meetingId], (current) =>
    current
      ? {
          ...current,
          transcriptEditVersion,
          segments: mergeMeetingSegment(current.segments, segment),
        }
      : current,
  );
}
