import { useIsMutating, useQueryClient } from "@tanstack/react-query";
import { getBackendSession } from "@/lib/backend-session";
import { useMeetingMutation } from "./useMeetingSession";
import { useI18n } from "@/i18n";
import { toast } from "@/hooks/use-toast";
import { apiJson } from "@/lib/api-json";
import type { MeetingSummary } from "@/lib/api-types";
import { applyMeetingSummaryEvent, refreshMeetingDetail } from "@/lib/meeting-cache";

type Command = { id: string; action: "pause" | "resume" | "stop" };

/** The workspace and the compact controls operate the same capture. A pending
 * command must stay pending when the user changes pages during the request. */
export function useMeetingControl() {
  const { t } = useI18n();
  const client = useQueryClient();
  const mutationKey = ["meeting-capture-control", getBackendSession().revision];
  const pending = useIsMutating({ mutationKey }) > 0;
  const { mutate } = useMeetingMutation({
    mutationKey,
    mutationFn: ({ id, action }: Command) =>
      apiJson<MeetingSummary>("POST", `/api/meetings/${encodeURIComponent(id)}/${action}`),
    onSuccess: (meeting, { action }) => {
      applyMeetingSummaryEvent(client, meeting);
      if (action === "stop") void refreshMeetingDetail(client, meeting.id);
    },
    onError: (error) =>
      toast({ variant: "destructive", title: t("Meeting control failed"), description: t(error.message) }),
  });
  return {
    isPending: pending,
    mutate(command: Command) {
      if (!client.isMutating({ mutationKey })) mutate(command);
    },
  };
}
