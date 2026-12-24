import { useCallback, useEffect, useRef, useState, type MouseEvent } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useLocation } from "wouter";
import { toast } from "@/hooks/use-toast";
import type { TranscriptHistoryViewMode } from "@/hooks/use-transcript-history-panel-state";
import { useI18n } from "@/i18n";
import type { TranscriptDeleteResponse, TranscriptHistoryItem, TranscriptType } from "@/lib/api-types";
import { apiUrl } from "@/lib/backend";
import { fetchAndReadWithTimeout } from "@/lib/fetch-with-timeout";
import { dropDeletedTranscript, hideTranscript } from "@/lib/hidden-transcripts";
import { preloadRouteChunk } from "@/lib/route-preload";
import { rememberHistoryCard } from "@/lib/transcript-history-navigation";
import { forgetTranscript, invalidateTranscripts } from "@/lib/transcript-cache";
import { friendlyError } from "@/lib/request-errors";
import { useTranscriptCopy } from "./use-transcript-copy";

export interface TranscriptHistoryCardProps {
  item: TranscriptHistoryItem;
  viewMode: TranscriptHistoryViewMode;
  isDeleting: boolean;
  isCopying: boolean;
  copied: boolean;
  onDelete: (event: MouseEvent, id: string, status: string) => void;
  onCopy: (event: MouseEvent, id: string) => void;
  onNavigate: (id: string, card: HTMLElement) => void;
  onIntent: (id: string | null, now?: boolean) => void;
  onTranscriptChange: (id: string) => void;
}

/** Long enough to skip rows the pointer only crosses, short enough to finish before a click. */
export const INTENT_DWELL_MS = 150;

// One notification is visible at a time. The success of another deletion that
// ran at the same time, also from another tab, must not replace a failure.
const deletions = new WeakMap<QueryClient, { running: number; failed: boolean }>();

/** An empty body is a valid answer. A connection that stalls while sending one is not. */
async function readDeletion(response: Response) {
  const deleted = (await response.json().catch((error: unknown) => {
    if ((error as Error | null)?.name === "SyntaxError") return null;
    throw error;
  })) as TranscriptDeleteResponse | null;
  return { ok: response.ok, statusText: response.statusText, deleted };
}

export function useTranscriptHistoryActions(type: TranscriptType, viewMode: TranscriptHistoryViewMode) {
  const [, setLocation] = useLocation();
  const client = useQueryClient();
  const { t } = useI18n();
  const [deletingIds, setDeletingIds] = useState<ReadonlySet<string>>(new Set());
  const deletingRef = useRef(new Set<string>());
  const { copy, cancelCopy, copiedId, isCopying } = useTranscriptCopy(type);

  const refreshHistory = useCallback(
    (id?: string) => invalidateTranscripts(client, new Set([type]), id ? new Set([id]) : undefined),
    [client, type],
  );

  const deleteTranscript = useCallback(
    async (event: MouseEvent, id: string, status: string) => {
      event.stopPropagation();
      const deleting = deletingRef.current;
      if (deleting.has(id)) return;
      cancelCopy(id);
      deleting.add(id);
      setDeletingIds(new Set(deleting));
      // Stopping a running job can take seconds and may be refused, so its row
      // stays visible as busy. A finished transcript only needs the disk write.
      const batch = deletions.get(client) ?? { running: 0, failed: false };
      deletions.set(client, batch);
      batch.running += 1;
      const restore = status === "processing" ? undefined : hideTranscript(client, id);
      try {
        const { ok, statusText, deleted } = await fetchAndReadWithTimeout(
          apiUrl(`/api/transcripts/${encodeURIComponent(id)}`),
          { method: "DELETE", credentials: "include" },
          15_000,
          readDeletion,
        );
        if (!ok || deleted?.success === false) {
          throw new Error(deleted?.message || (!ok && statusText) || t("Delete failed"));
        }
        forgetTranscript(client, id);
        await dropDeletedTranscript(client, type, id);
        restore?.();
        refreshHistory();
        if (batch.failed) return;
        toast({ title: t("Deleted"), description: t("Transcript removed successfully."), duration: 2000 });
      } catch (error) {
        restore?.();
        batch.failed = true;
        toast({ title: t("Delete failed"), description: t(friendlyError(error, "Delete failed")), duration: 4000 });
      } finally {
        deleting.delete(id);
        batch.running -= 1;
        if (!batch.running) deletions.delete(client);
        setDeletingIds(new Set(deleting));
      }
    },
    [cancelCopy, client, refreshHistory, t, type],
  );

  const copyTranscript = useCallback(
    (event: MouseEvent, id: string) => {
      event.stopPropagation();
      if (!deletingRef.current.has(id)) void copy(id);
    },
    [copy],
  );

  const navigateToTranscript = useCallback(
    (id: string, card?: HTMLElement) => {
      const fromHistory = card && rememberHistoryCard(id, card);
      setLocation(
        `/transcript/${encodeURIComponent(id)}`,
        fromHistory ? { state: { fromTranscriptHistory: true } } : undefined,
      );
    },
    [setLocation],
  );
  const intent = useRef<number | undefined>(undefined);
  const preloadTranscript = useCallback(
    (id: string | null, now = false) => {
      window.clearTimeout(intent.current);
      if (!id) return;
      const load = () => {
        void preloadRouteChunk("/transcript/")?.catch(() => undefined);
        void client.prefetchQuery({ queryKey: ["/api/transcripts", id] });
      };
      if (now) load();
      else intent.current = window.setTimeout(load, INTENT_DWELL_MS);
    },
    [client],
  );
  useEffect(() => () => window.clearTimeout(intent.current), []);

  const cardProps = useCallback(
    (item: TranscriptHistoryItem): TranscriptHistoryCardProps => ({
      item,
      viewMode,
      isDeleting: deletingIds.has(item.id),
      isCopying,
      copied: copiedId === item.id,
      onDelete: deleteTranscript,
      onCopy: copyTranscript,
      onNavigate: navigateToTranscript,
      onIntent: preloadTranscript,
      onTranscriptChange: refreshHistory,
    }),
    [
      viewMode,
      deletingIds,
      isCopying,
      copiedId,
      deleteTranscript,
      copyTranscript,
      navigateToTranscript,
      preloadTranscript,
      refreshHistory,
    ],
  );

  return { cardProps, navigateToTranscript, refreshHistory };
}
