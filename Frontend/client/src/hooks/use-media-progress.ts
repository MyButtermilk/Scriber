import { useCallback, useEffect, useMemo, useSyncExternalStore } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { TranscriptHistoryItem } from "@/lib/api-types";
import { currentProgress, mediaProgressFor } from "@/lib/media-progress";

export function useMediaProgress(item: TranscriptHistoryItem) {
  const feed = mediaProgressFor(useQueryClient());
  const id = item.id;
  const subscribe = useCallback((notify: () => void) => feed.subscribe(id, notify), [feed, id]);
  const live = useSyncExternalStore(subscribe, () => feed.snapshot(id));
  const frame = useMemo(() => currentProgress(item, live), [item, live]);
  // Keep the newest REST observation for a subsequent switch to a different
  // cached view. A later socket event always takes precedence.
  useEffect(() => {
    if (!item.progress) return;
    const saved = currentProgress(item);
    if (saved) feed.push(item.id, saved.source, item.progress);
  }, [feed, item]);
  return { frame, allowLegacyProgress: !live && !item.progress };
}
