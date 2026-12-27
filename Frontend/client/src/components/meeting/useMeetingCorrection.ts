import { useCallback, useMemo, useState } from "react";
import type { MeetingSegment, MeetingState } from "@/lib/api-types";
import type { DisplayMeetingSegment } from "@/lib/meeting-segment-display";
import { createTextDraftStore, type TextDraftStore } from "@/lib/text-draft-store";

export interface MeetingCorrection {
  segment: DisplayMeetingSegment;
  expectedEditVersion: number;
  draft: TextDraftStore;
}

export function canCorrectTranscript(state: MeetingState) {
  return state === "ready" || state === "analysis_failed";
}

export function sameCorrectionTarget(original: MeetingSegment, current: MeetingSegment) {
  return (
    original.meetingId === current.meetingId &&
    original.id === current.id &&
    original.revision === current.revision &&
    original.editVersion === current.editVersion &&
    original.text === current.text
  );
}

/** Filters and tabs can unmount the entire transcript. Keep one open correction
 * per meeting here, with keystrokes subscribed to only by the transcript. */
export function useMeetingCorrection(meetingId: string | undefined, expectedEditVersion = 0) {
  const [corrections, setCorrections] = useState(() => new Map<string, MeetingCorrection>());
  const active = meetingId ? corrections.get(meetingId) : undefined;
  const beginEdit = useCallback(
    (segment: DisplayMeetingSegment) => {
      // Explicitly reviewing a changed passage updates the base, never the draft.
      const draft = active?.segment.id === segment.id ? active.draft : createTextDraftStore(segment.text);
      setCorrections((current) => new Map(current).set(segment.meetingId, { segment, expectedEditVersion, draft }));
    },
    [active, expectedEditVersion],
  );
  const cancelEdit = useCallback(() => {
    if (!active) return;
    const id = active.segment.meetingId;
    setCorrections((current) => {
      // A late save belongs to the editor which submitted it.
      if (current.get(id) !== active) return current;
      const next = new Map(current);
      next.delete(id);
      return next;
    });
  }, [active]);
  return useMemo(() => ({ active, beginEdit, cancelEdit }), [active, beginEdit, cancelEdit]);
}

export type MeetingCorrectionEditor = ReturnType<typeof useMeetingCorrection>;
