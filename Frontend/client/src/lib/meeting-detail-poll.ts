import type { QueryClient } from "@tanstack/react-query";
import type { MeetingDetail, MeetingsResponse } from "./api-types";

// Events patch `updatedAt` without its transcript. Only this field tells
// which version the last complete read of a processing meeting contained.
type ReadDetail = MeetingDetail & { readUpdatedAt?: string };

const isProcessing = ({ state }: MeetingDetail) => ["stopping", "finalizing", "analyzing"].includes(state);

/**
 * Read a meeting for its open page. While it is processed, a poll asks only
 * for the compact active meeting. The complete detail follows when it changed,
 * processing ended, the meeting is gone or a refresh was requested. Without a
 * socket the last live segments of a stopping meeting arrive only with the
 * complete detail.
 */
export function pollMeetingDetail(
  client: QueryClient,
  meetingId: string,
  websocketConnected: boolean,
  readActive: () => Promise<MeetingsResponse>,
  readDetail: () => Promise<MeetingDetail | null>,
): Promise<MeetingDetail | null> {
  const queryKey = ["/api/meetings", meetingId];
  const readComplete = async (): Promise<ReadDetail | null> => {
    const detail = await readDetail();
    return detail && isProcessing(detail) ? { ...detail, readUpdatedAt: detail.updatedAt } : detail;
  };
  const cached = client.getQueryState<MeetingDetail | null>(queryKey);
  if (!cached?.data || cached.isInvalidated || !isProcessing(cached.data)) return readComplete();
  if (cached.data.state === "stopping" && !websocketConnected) return readComplete();
  return readActive().then(({ activeMeeting }) => {
    const current = client.getQueryData<ReadDetail | null>(queryKey);
    return current && activeMeeting?.id === meetingId && activeMeeting.updatedAt === current.readUpdatedAt
      ? { ...current, ...activeMeeting }
      : readComplete();
  });
}
