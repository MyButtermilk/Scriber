import { getBackendSession } from "@/lib/backend-session";
import type { MeetingNotesSaveQueue } from "./useMeetingNotesAutosave";

// Keep drafts inside one backend session and one workspace. A change of
// access retires pending callbacks too, even if the same IDs reappear.
type NoteSessions = WeakMap<object, Map<string, MeetingNotesSaveQueue>>;
const sessionsByBackend = new WeakMap<ReturnType<typeof getBackendSession>, NoteSessions>();

export function meetingNoteSessions(): NoteSessions {
  const backend = getBackendSession();
  let sessions = sessionsByBackend.get(backend);
  if (!sessions) {
    sessions = new WeakMap();
    sessionsByBackend.set(backend, sessions);
  }
  return sessions;
}

export function discardMeetingNotes(scope: object, meetingId: string) {
  meetingNoteSessions()
    .get(scope)
    ?.forEach((queue) => {
      if (queue.meetingId === meetingId) queue.discard();
    });
}
