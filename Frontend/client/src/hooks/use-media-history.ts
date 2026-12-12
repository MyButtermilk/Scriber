import { useMemo } from "react";
import { useTranscriptHistoryQuery } from "@/hooks/use-transcript-history-query";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { isCompletedStep } from "@/lib/transcript-processing";

function processing(item: TranscriptHistoryItem) {
  return item.status === "processing" && (item.type !== "youtube" || !isCompletedStep(item.step));
}

/** Searching saved transcripts must not hide a running job's Stop button.
 * Both observers share the same history pages until the user filters them. */
export function useMediaHistory(type: "file" | "youtube", q: string) {
  const query = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type, q });
  const all = useTranscriptHistoryQuery<TranscriptHistoryItem>({ type, q: "" }).items;
  const recent = useMemo(() => query.items.filter((item) => !processing(item)), [query.items]);
  const active = useMemo(() => {
    const items = all.filter(processing);
    if (!q || query.isPlaceholderData || query.items === all) return items;
    // A search can reach an older active job beyond the last loaded page.
    const known = new Set(all.map((item) => item.id));
    return items.concat(query.items.filter((item) => processing(item) && !known.has(item.id)));
  }, [all, query.items, q, query.isPlaceholderData]);
  return { query, active, recent };
}
