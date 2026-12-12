import type { TranscriptHistoryItem } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchJsonWithTimeout } from "@/lib/fetch-with-timeout";

type RecoveryState = Pick<TranscriptHistoryItem, "id" | "type" | "status" | "resumeAvailable">;

/** Recheck only on user intent. A failed, stale or incomplete lookup never authorizes a new paid request. */
export async function readMediaRetryState(id: string, type: "file" | "youtube", signal: AbortSignal) {
  const result = await fetchJsonWithTimeout<RecoveryState>(
    apiUrl(`/api/transcripts/${encodeURIComponent(id)}?view=recovery`),
    { credentials: "include", cache: "no-store", signal },
  );
  if (result?.id !== id || result.type !== type || typeof result.resumeAvailable !== "boolean") {
    throw new Error("Missing recovery state");
  }
  if (result.status !== "failed" && result.status !== "stopped") return "changed";
  return result.resumeAvailable ? "resume" : result.status;
}
