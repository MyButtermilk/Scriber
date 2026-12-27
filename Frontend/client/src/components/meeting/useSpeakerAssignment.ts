import { useIsMutating, useQueryClient } from "@tanstack/react-query";
import { getBackendSession } from "@/lib/backend-session";
import { useMeetingMutation } from "./useMeetingSession";
import { apiJson } from "@/lib/api-json";
import type { MeetingSpeakerAssignmentConfirmationResponse, MeetingSpeakerSuggestionSource } from "@/lib/api-types";
import { applyMeetingSpeakerAssignment } from "@/lib/meeting-cache";

type Assignment =
  | { displayName: string }
  | { participantId: string | null; suggestionSource: MeetingSpeakerSuggestionSource | "manual" };

export function normalizeSpeakerName(value: string) {
  return value.trim().replace(/\s+/g, " ");
}

/** Both the transcript and participant list edit this one meeting-local identity.
 * The legacy speaker PATCH would also rename the saved voice on this device. */
export function useSpeakerAssignment(meetingId: string, speakerId: string, onConfirmed?: () => void) {
  const client = useQueryClient();
  const mutationKey = ["/api/meetings", meetingId, "speaker-assignments", speakerId, getBackendSession().revision];
  const pending = useIsMutating({ mutationKey }) > 0;
  const mutation = useMeetingMutation({
    mutationKey,
    mutationFn: (assignment: Assignment) =>
      apiJson<MeetingSpeakerAssignmentConfirmationResponse>(
        "PATCH",
        `/api/meetings/${meetingId}/speakers/${speakerId}/attendee`,
        { ...assignment, confirmed: true },
      ),
    onSuccess: (response) => {
      applyMeetingSpeakerAssignment(client, meetingId, response);
      // The list retains drafts when a row unmounts. Retire a confirmed one
      // even when the response arrives after the disclosure was collapsed.
      onConfirmed?.();
    },
  });
  return {
    pending,
    failed: mutation.isError,
    reset: mutation.reset,
    save(assignment: Assignment, onSuccess: () => void) {
      // The second activation can arrive before React updates the disabled state.
      if (client.isMutating({ mutationKey })) return;
      mutation.mutate(assignment, { onSuccess });
    },
  };
}
