import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import type { MeetingsResponse } from "./api-types";
import { apiUrl } from "./backend";
import { fetchWithTimeout } from "./fetch-with-timeout";
import { ACTIVE_MEETING_QUERY_PATH, isActiveMeetingState, MEETING_LIST_QUERY_KEY } from "./meeting-cache";

/** One compact read serves the status bar, the desktop tray and idle preloading. */
export function activeMeetingQuery(client: QueryClient) {
  return {
    queryKey: MEETING_LIST_QUERY_KEY,
    staleTime: 10_000,
    queryFn: async ({ signal }: { signal: AbortSignal }) => {
      const current = () => client.getQueryData<MeetingsResponse>(MEETING_LIST_QUERY_KEY);
      const before = current();
      const response = await fetchWithTimeout(
        apiUrl(ACTIVE_MEETING_QUERY_PATH),
        { credentials: "include", signal },
        15_000,
      );
      if (!response.ok) throw new Error(`Meeting status failed (${response.status})`);
      const snapshot: MeetingsResponse = await response.json();
      const latest = current();
      // A lifecycle event can beat the initial response or a reconnect read.
      // Keep that newer event, including a terminal state clearing the meeting.
      if (latest && latest !== before) {
        if (latest.activeMeeting !== before?.activeMeeting && (latest.activeMeeting || before?.activeMeeting)) {
          return latest;
        }
        const id = snapshot.activeMeeting?.id;
        if (id && latest.items.some((item) => item.id === id && !before?.items.includes(item))) {
          return latest;
        }
      }
      return snapshot;
    },
  };
}

// The meeting bar owns refreshing. Consumers subscribe to lifecycle changes
// without refetching or reacting to every change in the meeting metadata.
function selectActiveMeeting({ activeMeeting }: MeetingsResponse) {
  if (!activeMeeting || !isActiveMeetingState(activeMeeting.state)) return null;
  return {
    path: `/meetings/${encodeURIComponent(activeMeeting.id)}`,
    state: activeMeeting.state,
    // Transcription and analysis use saved audio, so dictation can run then.
    usesMicrophone: !["finalizing", "analyzing"].includes(activeMeeting.state),
  };
}

export function useActiveMeeting() {
  const client = useQueryClient();
  return useQuery({
    ...activeMeetingQuery(client),
    enabled: false,
    select: selectActiveMeeting,
  }).data;
}

export function activeMeetingPath(client: QueryClient) {
  const data = client.getQueryData<MeetingsResponse>(MEETING_LIST_QUERY_KEY);
  return data && selectActiveMeeting(data)?.path;
}
